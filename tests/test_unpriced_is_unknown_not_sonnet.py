"""An unpriceable session reads "unknown", is never charged as Sonnet, and is
never summed as zero.

Why this exists. `pricing.py` is careful: `normalise_model()` and `cost_of()`
both return None rather than guess, and say so in their docstrings -- "an
unpriced model must never silently cost 0, and must never silently be charged as
something else". Every caller then undid it.

`scanner.compute_cost()` caught `cost_of() -> None` and fell through to
`MODEL_PRICING.get(model, MODEL_PRICING["claude-sonnet"])`, where `model` comes
from `scanner.normalize_model()` -- which answers "claude-sonnet" for anything
that is not opus or haiku, including an empty string. So a model burnctl cannot
name was billed at Claude-3-era Sonnet rates ($3/$15) and stored with
`cost_source` NULL, indistinguishable from the 79.3% of historical rows that are
legitimately legacy-priced. `pricing.py`'s own module docstring names the
consequence: "Unrecognised models -- Fable included, at a real $10/$50 -- fall
through to claude-sonnet".

The old contract was `TestFallbackIsNeverZero` in tests/test_scanner_repricing.py:
"an unpriced model must never cost 0". That intent is right and is kept. What was
wrong is that it offered only two options -- 0 or a guess -- and picked the
guess. There is a third: **None**, which is not 0, is not a guess, and survives
to SQLite as NULL. That is also what the project's own governance requires:
unknown cost is null, not zero.

So:

  1. An unpriceable model yields (None, "unpriced"). Not a number, and the
     reason is named rather than left as a NULL cost_source that means
     "legacy-priced" everywhere else.
  2. It is specifically NOT the Sonnet figure -- asserted against the number the
     old fallback actually produced, so a regression cannot pass by accident.
  3. A priced model is unaffected, including Fable, which IS in the table at
     $10/$50 and whose family key is "claude-sonnet". Fable is the case that
     proves the fix is keyed on the exact ID and not on the family.
  4. The analyzer does not crash on a NULL cost, does not coerce it to 0, still
     counts the row's TOKENS (those are measured), and reports how many rows it
     could not price so a total can be read honestly.

Point 4 matters because `analyzer.py` summed costs in Python
(`sum(r["cost_usd"] for r in rows_30d)`), which raises TypeError on None. The
tempting one-character fix, `or 0`, is the exact failure this file forbids.

Stdlib only; unittest.
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import analyzer  # noqa: E402
import db  # noqa: E402
import pricing  # noqa: E402
import scanner  # noqa: E402
from config import MODEL_PRICING  # noqa: E402

M = 1_000_000

# Model strings pricing.py genuinely cannot name. Each would have been charged
# as Sonnet by the old fallback.
UNPRICEABLE = ("claude-nonesuch-9", "gpt-5.6-sol", "<synthetic>", "", None)


class UnpriceableIsUnknown(unittest.TestCase):

    def test_unpriceable_model_costs_unknown_not_a_number(self):
        for raw in UNPRICEABLE:
            with self.subTest(model_raw=raw):
                cost, source = scanner.compute_cost(
                    "claude-sonnet", M, 0, 0, 0, model_raw=raw)
                self.assertIsNone(
                    cost,
                    f"{raw!r} was priced at {cost} -- burnctl cannot name this "
                    "model, so any number is invented")
                self.assertEqual(
                    source, "unpriced",
                    "the reason must be named: a NULL cost_source already means "
                    "'legacy family table' on 79.3% of historical rows")

    def test_it_is_specifically_not_the_sonnet_number(self):
        """Pinned against the figure the old fallback really produced."""
        sonnet = MODEL_PRICING["claude-sonnet"]["input"]  # 3.00, Claude-3 era
        would_have_been = (M / M) * sonnet
        cost, _ = scanner.compute_cost(
            "claude-sonnet", M, 0, 0, 0, model_raw="claude-nonesuch-9")
        self.assertNotEqual(cost, would_have_been)
        self.assertIsNone(cost)

    def test_unknown_is_not_zero(self):
        """None and 0.0 are different answers. 0 would hide the row in a sum."""
        cost, _ = scanner.compute_cost(
            "claude-sonnet", M, M, M, M, model_raw="gpt-5.6-sol")
        self.assertIsNone(cost)
        self.assertNotEqual(cost, 0)
        self.assertNotEqual(cost, 0.0)

    def test_priced_models_are_untouched(self):
        cost, source = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0, model_raw="claude-opus-5")
        self.assertEqual(source, "transcript-exact")
        self.assertAlmostEqual(cost, 5.00, places=6)

    def test_fable_is_priced_from_its_exact_id_not_its_family(self):
        """The case pricing.py's docstring calls out. Fable's family key is
        "claude-sonnet" ($3 legacy) but its real input rate is $10."""
        self.assertEqual(scanner.normalize_model("claude-fable-5"), "claude-sonnet")
        self.assertEqual(pricing.PRICES["claude-fable-5"]["input"], 10.00)
        cost, source = scanner.compute_cost(
            "claude-sonnet", M, 0, 0, 0, model_raw="claude-fable-5")
        self.assertEqual(source, "transcript-exact")
        self.assertAlmostEqual(cost, 10.00, places=6)


class AnalyzerKeepsTotalsHonest(unittest.TestCase):
    """A NULL cost must not crash, must not become 0, and must be reported."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="burnctl-unpriced-")
        self.db_path = os.path.join(self.tmp, "data", "usage.db")
        self._orig = db.DB_PATH
        db.DB_PATH = self.db_path
        db.init_db()
        self.conn = db.get_conn()
        now = int(__import__("time").time())
        # Two priced rows at $1.00 each, one unpriceable row with known tokens.
        rows = [
            ("s-priced-1", now - 100, "alpha", "personal_max", "claude-opus",
             1000, 1000, 0, 0, 1.00, "transcript-exact"),
            ("s-priced-2", now - 200, "alpha", "personal_max", "claude-opus",
             1000, 1000, 0, 0, 1.00, "transcript-exact"),
            ("s-unpriced", now - 300, "alpha", "personal_max", "claude-sonnet",
             5000, 5000, 0, 0, None, "unpriced"),
        ]
        self.conn.executemany(
            "INSERT INTO sessions (session_id, timestamp, project, account, "
            "model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_creation_tokens, cost_usd, cost_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
        self.conn.commit()

    def tearDown(self):
        try:
            self.conn.close()
        except Exception:
            pass
        db.DB_PATH = self._orig
        __import__("shutil").rmtree(self.tmp, ignore_errors=True)

    def test_account_metrics_does_not_crash_on_a_null_cost(self):
        am = analyzer.account_metrics(self.conn, "personal_max")
        self.assertIsInstance(am["total_cost_30d"], float)

    def test_total_excludes_the_unpriced_row_rather_than_adding_zero(self):
        am = analyzer.account_metrics(self.conn, "personal_max")
        self.assertAlmostEqual(am["total_cost_30d"], 2.00, places=2,
                               msg="the two priced rows, and only those")

    def test_the_unpriced_row_is_counted_and_reported(self):
        am = analyzer.account_metrics(self.conn, "personal_max")
        self.assertEqual(
            am.get("unpriced_rows_30d"), 1,
            "a total that silently drops a row is not an honest total")

    def test_tokens_of_an_unpriced_row_still_count(self):
        """Cost is unknown; the token counts are measured and must not vanish."""
        projs = analyzer.project_metrics(self.conn, "personal_max")
        alpha = [p for p in projs if p["name"] == "alpha"][0]
        self.assertEqual(alpha["total_tokens"], 1000 + 1000 + 1000 + 1000 + 5000 + 5000)
        self.assertAlmostEqual(alpha["cost_usd_30d"], 2.00, places=2)
        self.assertEqual(alpha.get("unpriced_rows"), 1)


class StatsCellNeverReadsZeroForUnknown(unittest.TestCase):
    """The presentation layer is where a human meets the number, so "unknown
    counted as zero" is worse here than in the scanner. Found by rendering the
    table: a fully-unpriced project printed "$0.00" even while the TOTAL beneath
    it was correctly excluding the row."""

    def setUp(self):
        import cli
        self.fmt = cli._fmt_cost_30d

    def test_fully_unpriced_project_reads_unknown(self):
        cell = self.fmt({"cost_usd_30d": 0, "unpriced_rows": 1})
        self.assertIn("unknown", cell)
        self.assertNotIn("0.00", cell)

    def test_partly_unpriced_project_is_marked_partial(self):
        cell = self.fmt({"cost_usd_30d": 0.40, "unpriced_rows": 1})
        self.assertIn("0.40", cell)
        self.assertTrue(cell.rstrip().endswith("?"),
                        f"a partial total must say so: {cell!r}")

    def test_fully_priced_project_is_a_plain_amount(self):
        cell = self.fmt({"cost_usd_30d": 1.00, "unpriced_rows": 0})
        self.assertIn("1.00", cell)
        self.assertNotIn("?", cell)
        self.assertNotIn("unknown", cell)

    def test_every_cell_is_the_same_width_so_the_table_still_aligns(self):
        widths = {
            len(self.fmt({"cost_usd_30d": 0, "unpriced_rows": 1})),
            len(self.fmt({"cost_usd_30d": 0.40, "unpriced_rows": 1})),
            len(self.fmt({"cost_usd_30d": 1.00, "unpriced_rows": 0})),
            len(self.fmt({"cost_usd_30d": 1234.56, "unpriced_rows": 0})),
        }
        self.assertEqual(len(widths), 1, f"ragged cost column: widths {widths}")


if __name__ == "__main__":
    unittest.main()

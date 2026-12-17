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

    def test_a_real_model_outside_the_exact_table_keeps_its_money(self):
        """The correction to the first version of this fix.

        claude-3-7-sonnet-*, claude-3-opus-* and claude-3-5-sonnet-* are real
        models that simply are not among pricing.py's exact ids.
        The first fix returned None for them, and their real money left every
        total -- worse than the bug it replaced, because pricing.legacy_drift()
        records that the legacy sonnet rate is "exactly right on
        input/output/cache_read". A family NAMED in the string is evidence; the
        family table is a labelled approximation of it.
        """
        for raw, expected in (("claude-3-7-sonnet-20250219", 3.00),
                              ("claude-3-opus-20240229", 15.00),
                              ("claude-3-5-sonnet-20241022", 3.00),
                              ("claude-haiku-3-5", 0.25)):
            with self.subTest(model_raw=raw):
                cost, source = scanner.compute_cost(
                    "claude-sonnet", M, 0, 0, 0, model_raw=raw)
                self.assertEqual(source, "family-approx",
                                 "an approximation must not pass as exact")
                self.assertAlmostEqual(cost, expected, places=6)

    def test_the_family_must_be_named_in_the_string_not_defaulted(self):
        """The line between approximation and invention. normalize_model()
        answers "claude-sonnet" for all four of these; _family_from_raw must
        not."""
        for raw in ("gpt-5.6-sol", "<synthetic>", "", None, "mystery-model-7"):
            with self.subTest(model_raw=raw):
                self.assertIsNone(scanner._family_from_raw(raw))
        for raw, fam in (("claude-sonnet-4-5", "claude-sonnet"),
                         ("CLAUDE-OPUS-4-1", "claude-opus"),
                         ("us.anthropic.claude-haiku-3-5-v1:0", "claude-haiku")):
            with self.subTest(model_raw=raw):
                self.assertEqual(scanner._family_from_raw(raw), fam)

    def test_fable_is_never_approximated_from_a_family(self):
        """Fable's family key is "claude-sonnet" ($3) and its real rate is $10.
        An unknown fable snapshot must be unpriced, not billed at a third."""
        self.assertIsNone(scanner._family_from_raw("claude-fable-9-20270101"))
        cost, source = scanner.compute_cost(
            "claude-sonnet", M, 0, 0, 0, model_raw="claude-fable-9-20270101")
        self.assertIsNone(cost)
        self.assertEqual(source, "unpriced")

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
        # The guarantee is not "None != 0" -- that is trivially true and proves
        # nothing. It is that a CONSUMER cannot turn it into 0. Asserted for
        # real in AnalyzerKeepsTotalsHonest and CostReadersSurviveAnUnpricedRow
        # below, which is where `or 0` would have hidden.
        self.assertNotIsInstance(cost, float)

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


class _UnpricedDbFixture(unittest.TestCase):
    """Temp DB: two priced rows at $1.00 and one unpriceable row."""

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


class AnalyzerKeepsTotalsHonest(_UnpricedDbFixture):
    """A NULL cost must not crash, must not become 0, and must be reported."""

    def test_account_metrics_does_not_crash_on_a_null_cost(self):
        am = analyzer.account_metrics(self.conn, "personal_max")
        # float() in account_metrics, not luck: sum([]) is int 0, so on an
        # all-unpriced account this assertion used to hold only because the
        # fixture happened to contain priced rows.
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
        """Pinned at magnitudes large enough to actually expose raggedness.

        This assertion has now been wrong twice in the same way, because both
        times it pinned a value too small to break: "$%8.2f" vs "$%7.2f?" match
        below $10,000, and padding to a constant 10 matches below $100,000. So
        the values here deliberately cross both thresholds, and the formatter
        takes an explicit shared width computed from the data instead of a
        constant.
        """
        import cli
        rows = [
            {"cost_usd_30d": 0, "unpriced_rows": 1},         # unknown
            {"cost_usd_30d": 0.40, "unpriced_rows": 1},      # partial
            {"cost_usd_30d": 1.00, "unpriced_rows": 0},
            {"cost_usd_30d": 1234.56, "unpriced_rows": 0},
            {"cost_usd_30d": 123456.78, "unpriced_rows": 1},  # 11 chars unpadded
            {"cost_usd_30d": 999999999.99, "unpriced_rows": 1},
        ]
        width = cli._cost_cell_width([self.fmt(r) for r in rows])
        widths = {len(self.fmt(r, width)) for r in rows}
        self.assertEqual(len(widths), 1,
                         f"ragged cost column: widths {widths}")
        self.assertGreaterEqual(width, 10, "never narrower than the header")

    def test_the_total_row_uses_the_same_formatter_as_the_projects(self):
        """An all-unpriced account printed a project cell reading "unknown" and
        a TOTAL one line below reading "$0.00" -- the same unknown-as-zero
        defect in the row a reader is most likely to take away. The TOTAL built
        its cell inline; it now goes through _fmt_cost_30d."""
        total_all_unpriced = {"cost_usd_30d": 0.0, "unpriced_rows": 3}
        self.assertIn("unknown", self.fmt(total_all_unpriced))
        self.assertNotIn("0.00", self.fmt(total_all_unpriced))


class CostReadersSurviveAnUnpricedRow(_UnpricedDbFixture):
    """Every analyzer entry point, against a DB holding one NULL-cost row.

    This test exists because of a specific failure. The commit that introduced
    NULL costs claimed to have found the blast radius and fixed "four sites".
    It had missed two -- analyzer.py's model_rightsizing and
    compute_daily_snapshots -- and `burnctl brief` and `burnctl insights` both
    died with `TypeError: unsupported operand type(s) for +=: 'float' and
    'NoneType'` in front of the user. The hand-written list of call sites was
    the thing that was wrong, so the guard must not be another hand-written
    list: it enumerates the module and calls everything.

    A NULL cost is now a permanent possibility in this schema, so "does not
    crash on one" is a property of the whole read surface, not of the sites
    someone remembered.
    """

    # Writers and disk-walkers: excluded because they would mutate state or
    # read ~/.claude, not because they are exempt from the property.
    _SKIP = {
        "record_window_burn",       # writes
        "iter_jsonl_sessions",      # walks ~/.claude
        "audit_project",            # walks ~/.claude
        "classify_subagent_work",   # not conn-shaped
        "classify_waste_session",   # not conn-shaped
        "recommend_compact_threshold",  # needs a project argument
        "compute_context_rot",      # needs a project argument
        "_priced", "_fetch_rows", "_now", "_days_ago", "_today_midnight",
        "_f7_fallback",
    }

    def setUp(self):
        super().setUp()
        # An unpriced row in the OPUS family. model_rightsizing only sums cost
        # for opus-family rows, so a sonnet-only fixture leaves that site
        # uncovered -- which is how it survived the first sweep of this file.
        self.conn.execute(
            "INSERT INTO sessions (session_id, timestamp, project, account, "
            "model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_creation_tokens, cost_usd, cost_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("s-unpriced-opus", int(__import__("time").time()) - 400, "alpha",
             "personal_max", "claude-opus", 3000, 3000, 0, 0, None, "unpriced"))
        self.conn.commit()

    def test_no_analyzer_entry_point_crashes_on_a_null_cost(self):
        import inspect
        called = []
        for name, fn in sorted(vars(analyzer).items()):
            if not inspect.isfunction(fn) or fn.__module__ != "analyzer":
                continue
            if name in self._SKIP:
                continue
            params = list(inspect.signature(fn).parameters.values())
            if not params or params[0].name != "conn":
                continue
            if any(p.default is inspect.Parameter.empty
                   for p in params[1:]):
                continue   # needs an argument we cannot invent
            with self.subTest(function=name):
                try:
                    fn(self.conn)
                except TypeError as e:
                    if "NoneType" in str(e):
                        self.fail(
                            f"analyzer.{name} cannot read a NULL cost_usd: {e}")
                    raise
                called.append(name)
        self.assertGreater(
            len(called), 12,
            f"the sweep only reached {len(called)} functions ({called}); if the "
            "module was refactored this guard may be passing vacuously")

    def test_the_two_sites_that_were_missed_are_covered_by_name(self):
        """Named explicitly as well as swept, so a change to the sweep's
        filters cannot quietly drop the exact regressions it was built for."""
        analyzer.model_rightsizing(self.conn)
        analyzer.compute_daily_snapshots(self.conn)
        analyzer.full_analysis(self.conn)
        analyzer.generate_alerts(self.conn)


if __name__ == "__main__":
    unittest.main()

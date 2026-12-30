"""F3A: price claude-fable-5-2, recognise provider-prefixed ids, label Codex rows.

Three defects, each seen before the fix:
  1. claude-fable-5-2 was absent from pricing.PRICES, so a scan stored its rows
     as cost NULL / 'unpriced'.
  2. TD-59: normalise_model() never matched a Bedrock or Vertex spelling, so
     us.anthropic.claude-opus-5-v1:0 took the Claude-3 family rate.
  3. codex_scanner wrote rows with cost_source and model_exact both blank, which
     everywhere else means "legacy estimate, transcript lost".

Expected prices are literals copied from Anthropic's pricing page, not read back
from pricing.py: a test that derives them from the table cannot catch a typo.

Disposable databases only; BURNCTL_DB and HOME are always set explicitly.
Stdlib only; unittest.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import codex_scanner  # noqa: E402
import db  # noqa: E402
import pricing  # noqa: E402
import scanner  # noqa: E402

M = 1_000_000


class FableFiveTwoIsPriced(unittest.TestCase):
    """https://platform.claude.com/docs/en/about-claude/pricing.md, 2026-12-17."""

    def test_each_published_rate(self):
        for field, usd in (("input", 8.00), ("output", 40.00),
                           ("cache_read", 0.20), ("cache_5m", 10.00),
                           ("cache_1h", 16.00)):
            with self.subTest(field=field):
                self.assertAlmostEqual(
                    pricing.cost_of("claude-fable-5-2", {field: M}) or -1,
                    usd, places=6)

    def test_source_is_recorded(self):
        self.assertIn("platform.claude.com/docs/en/about-claude/pricing",
                      pricing.SOURCE)
        self.assertIn("2026-12-17", pricing.SOURCE)


class EveryModelOnThePricingPageIsListed(unittest.TestCase):
    """The whole model table on that page, figures as printed 2026-12-17.

    ADDED is what pricing.py lacked; LISTED is what it already had.

    USD per MTok: input, 5m write, 1h write, cache read, output.
    """

    ADDED = {
        "claude-mythos-5-2": (8.00, 10.00, 16.00, 0.20, 40.00),
        "claude-mythos-5":   (10.00, 12.50, 20.00, 1.00, 50.00),
        "claude-opus-4-5":   (5.00, 6.25, 10.00, 0.50, 25.00),
        "claude-opus-4-1":   (15.00, 18.75, 30.00, 1.50, 75.00),
        "claude-opus-4":     (15.00, 18.75, 30.00, 1.50, 75.00),
        "claude-sonnet-4-5": (3.00, 3.75, 6.00, 0.30, 15.00),
        "claude-sonnet-4":   (3.00, 3.75, 6.00, 0.30, 15.00),
    }
    LISTED = {
        "claude-fable-5-2":  (8.00, 10.00, 16.00, 0.20, 40.00),
        "claude-fable-5-1":  (10.00, 12.50, 20.00, 0.25, 50.00),
        "claude-mythos-5-1": (10.00, 12.50, 20.00, 0.25, 50.00),
        "claude-fable-5":    (10.00, 12.50, 20.00, 1.00, 50.00),
        "claude-opus-5-5":   (4.00, 5.00, 8.00, 0.20, 20.00),
        "claude-opus-5":     (5.00, 6.25, 10.00, 0.50, 25.00),
        "claude-opus-4-8":   (5.00, 6.25, 10.00, 0.50, 25.00),
        "claude-opus-4-7":   (5.00, 6.25, 10.00, 0.50, 25.00),
        "claude-opus-4-6":   (5.00, 6.25, 10.00, 0.50, 25.00),
        "claude-sonnet-5-5": (2.00, 2.50, 4.00, 0.10, 10.00),
        "claude-sonnet-5":   (2.00, 2.50, 4.00, 0.20, 10.00),
        "claude-sonnet-4-6": (3.00, 3.75, 6.00, 0.30, 15.00),
        "claude-haiku-5-5":  (0.10, 0.125, 0.20, 0.01, 0.50),
        "claude-haiku-4-5":  (1.00, 1.25, 2.00, 0.10, 5.00),
    }
    # Read 2026-12-30 from the same page. Before this, both fell to the legacy
    # family table: opus-5-6 at 15/75 (cache read 1.50), sonnet-5-6 at 3/15
    # (cache read 0.30), labelled family-approx.
    ADDED_2026_12_30 = {
        "claude-opus-5-6":   (4.00, 5.00, 8.00, 0.20, 20.00),
        "claude-sonnet-5-6": (2.00, 2.50, 4.00, 0.10, 10.00),
    }
    FIELDS = ("input", "cache_5m", "cache_1h", "cache_read", "output")

    def check(self, table):
        for model, rates in table.items():
            for field, usd in zip(self.FIELDS, rates):
                with self.subTest(model=model, field=field):
                    self.assertAlmostEqual(
                        pricing.cost_of(model, {field: M}) or -1, usd, places=6)

    def test_added_models(self):
        self.check(self.ADDED)

    def test_models_already_listed(self):
        self.check(self.LISTED)

    def test_models_added_2026_12_30(self):
        self.check(self.ADDED_2026_12_30)

    def test_the_table_is_exactly_the_page(self):
        self.assertEqual(set(pricing.PRICES),
                         set(self.ADDED) | set(self.LISTED)
                         | set(self.ADDED_2026_12_30))

    def test_the_scanner_labels_the_newest_two_exact(self):
        """scanner.compute_cost must price both from pricing.py, not the
        family table. One million of each of the five token kinds."""
        for raw, family, usd in (
                ("claude-opus-5-6", "claude-opus", 4 + 20 + 0.20 + 5 + 8),
                ("claude-sonnet-5-6", "claude-sonnet", 2 + 10 + 0.10 + 2.5 + 4)):
            with self.subTest(raw=raw):
                cost, source = scanner.compute_cost(
                    family, M, M, M, 2 * M, model_raw=raw,
                    cache_5m=M, cache_1h=M)
                self.assertEqual(source, "transcript-exact")
                self.assertAlmostEqual(cost, usd, places=6)

    def test_source_records_the_2026_12_30_read(self):
        self.assertIn("2026-12-30", pricing.SOURCE)

    def test_dated_ids_reach_them(self):
        for raw, want in (
                ("claude-opus-4-5-20251101", "claude-opus-4-5"),
                ("claude-opus-4-1-20250805", "claude-opus-4-1"),
                ("claude-opus-4-20250514", "claude-opus-4"),
                ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5"),
                ("claude-sonnet-4@20250514", "claude-sonnet-4")):
            with self.subTest(raw=raw):
                self.assertEqual(pricing.normalise_model(raw), want)


class ProviderSpellingsReachTheExactTable(unittest.TestCase):
    SPELLINGS = {
        # Bedrock ids exactly as Anthropic's docs list them.
        "anthropic.claude-opus-5": "claude-opus-5",
        "global.anthropic.claude-fable-5-2": "claude-fable-5-2",
        "us.anthropic.claude-opus-4-6-v1": "claude-opus-4-6",
        "eu.anthropic.claude-haiku-4-5-20251001-v1:0": "claude-haiku-4-5",
        "jp.anthropic.claude-opus-4-8": "claude-opus-4-8",
        "au.anthropic.claude-sonnet-5": "claude-sonnet-5",
        # Vertex snapshot separator.
        "claude-haiku-4-5@20251001": "claude-haiku-4-5",
        # The rest of TD-59.
        "us.anthropic.claude-opus-5-v1:0": "claude-opus-5",
        "claude-opus-5@20261101": "claude-opus-5",
        "CLAUDE-OPUS-5": "claude-opus-5",
        "  claude-opus-5\n": "claude-opus-5",
        "us.anthropic.claude-opus-4-6-v1[1m]": "claude-opus-4-6",
    }

    def test_spellings(self):
        for raw, want in self.SPELLINGS.items():
            with self.subTest(raw=raw):
                self.assertEqual(pricing.normalise_model(raw), want)

    def test_other_strings_are_still_refused(self):
        for raw in ("openai.gpt-5", "us.anthropic.claude-nonesuch-9-v1:0",
                    "us.anthropic.", "anthropic.", "us.claude-opus-5",
                    "evil.anthropic.claude-opus-5",
                    "us-gov.anthropic.claude-opus-5",
                    "apac.anthropic.claude-opus-5",
                    "us.us.anthropic.claude-opus-5",
                    "claude-opus-5-v1:0", "claude-opus-5@latest",
                    "xclaude-opus-5", "claude-opus-5x", "claude-opus",
                    "us.anthropic.claude-3-opus-20240229-v1:0"):
            with self.subTest(raw=raw):
                self.assertIsNone(pricing.normalise_model(raw))
                self.assertIsNone(pricing.cost_of(raw, {"input": M}))


class RegionalBedrockPremium(unittest.TestCase):
    """Regional Bedrock endpoints cost 10% more than global ones, so dropping
    the prefix and charging the base rate would be wrong and labelled exact."""

    def test_regional_prefixes_carry_ten_percent(self):
        for region in ("us", "eu", "jp", "au"):
            for field, usd in (("input", 5.50), ("output", 27.50),
                               ("cache_read", 0.55), ("cache_5m", 6.875),
                               ("cache_1h", 11.00)):
                with self.subTest(region=region, field=field):
                    self.assertAlmostEqual(
                        pricing.cost_of(region + ".anthropic.claude-opus-5",
                                        {field: M}) or -1, usd, places=6)

    def test_models_before_4_5_have_no_premium(self):
        """The page starts the premium at Sonnet 4.5, Haiku 4.5 and Opus 4.5."""
        for raw, usd in (
                ("us.anthropic.claude-opus-4-1-20250805-v1:0", 15.00),
                ("us.anthropic.claude-opus-4-20250514-v1:0", 15.00),
                ("us.anthropic.claude-sonnet-4-20250514-v1:0", 3.00),
                ("us.anthropic.claude-opus-4-5-20251101-v1:0", 5.50),
                ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", 3.30),
                ("us.anthropic.claude-haiku-4-5-20251001-v1:0", 1.10)):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(
                    pricing.cost_of(raw, {"input": M}) or -1, usd, places=6)

    def test_global_bare_and_first_party_do_not(self):
        for raw in ("global.anthropic.claude-opus-5",
                    "anthropic.claude-opus-5", "claude-opus-5"):
            with self.subTest(raw=raw):
                self.assertAlmostEqual(
                    pricing.cost_of(raw, {"input": M}) or -1, 5.00, places=6)

    def test_the_scanner_labels_it_exact_without_being_changed(self):
        cost, source = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0,
            model_raw="us.anthropic.claude-opus-5-v1:0")
        self.assertEqual(source, "transcript-exact")
        self.assertAlmostEqual(cost, 5.50, places=6)


class ScanStoresFableFiveTwoPriced(unittest.TestCase):
    """End to end: the real `scan` command, a real transcript, a real DB file."""

    def test_scan(self):
        with tempfile.TemporaryDirectory(prefix="burnctl-f3a-") as home:
            proj = os.path.join(home, ".claude", "projects", "-demo")
            os.makedirs(proj)
            stamp = datetime.fromtimestamp(
                time.time() - 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            line = {
                "type": "assistant", "sessionId": "s1", "requestId": "r1",
                "timestamp": stamp,
                "message": {
                    "role": "assistant", "id": "m1", "model": "claude-fable-5-2",
                    "content": [{"type": "text", "text": "x"}],
                    "usage": {
                        "input_tokens": 1000, "output_tokens": 2000,
                        "cache_read_input_tokens": 100000,
                        "cache_creation_input_tokens": 3000,
                        "cache_creation": {
                            "ephemeral_5m_input_tokens": 1000,
                            "ephemeral_1h_input_tokens": 2000}}}}
            with open(os.path.join(proj, "s1.jsonl"), "w") as fh:
                fh.write(json.dumps(line) + "\n")
            path = os.path.join(home, "disposable.db")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": home,
                   "BURNCTL_DB": path, "PYTHONDONTWRITEBYTECODE": "1"}
            run = subprocess.run(
                [sys.executable, os.path.join(REPO, "cli.py"), "scan"],
                env=env, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=120)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            conn = sqlite3.connect(path)
            try:
                rows = conn.execute("SELECT model_exact, cost_source, cost_usd "
                                    "FROM sessions").fetchall()
            finally:
                conn.close()
        self.assertEqual(len(rows), 1)
        exact, source, cost = rows[0]
        self.assertEqual((exact, source), ("claude-fable-5-2", "transcript-exact"))
        # .008 in + .080 out + .020 read + .010 5m write + .032 1h write
        self.assertAlmostEqual(cost, 0.150, places=6)


class CodexRowsAreLabelled(unittest.TestCase):

    def _scan(self, model):
        with tempfile.TemporaryDirectory(prefix="burnctl-f3a-codex-") as tmp:
            root = os.path.join(tmp, "sessions")
            os.makedirs(root)
            recs = [
                {"type": "session_meta", "payload": {
                    "session_id": "abc", "cwd": "/demo",
                    "timestamp": "2026-12-01T00:00:00Z"}},
                {"type": "turn_context", "payload": {"model": model}},
                {"type": "event_msg", "payload": {
                    "type": "token_count", "info": {"total_token_usage": {
                        "input_tokens": 1000, "cached_input_tokens": 100,
                        "output_tokens": 10}}}},
            ]
            with open(os.path.join(root, "rollout-1.jsonl"), "w") as fh:
                fh.write("\n".join(json.dumps(r) for r in recs) + "\n")
            path = os.path.join(tmp, "data", "usage.db")
            original = db.DB_PATH
            db.DB_PATH = path
            try:
                db.init_db()
                codex_scanner.scan_codex_sessions(root)
                conn = sqlite3.connect(path)
                try:
                    return conn.execute(
                        "SELECT account, model, model_exact, cost_source, "
                        "cost_usd FROM sessions").fetchall()
                finally:
                    conn.close()
            finally:
                db.DB_PATH = original

    def test_row_names_its_model_and_its_price_source(self):
        rows = self._scan("GPT-5.6-Sol")
        self.assertEqual(len(rows), 1)
        account, model, exact, source, cost = rows[0]
        self.assertEqual((account, model), ("codex", "gpt-5.6-sol"))
        self.assertEqual(exact, "gpt-5.6-sol")
        self.assertEqual(source, "codex-config")
        # Labelling must not move the money: 1000*5 + 10*30 + 100*0.5, per 1M.
        self.assertAlmostEqual(cost, 0.00535, places=8)

    def test_label_does_not_claim_the_anthropic_table(self):
        self.assertNotEqual(self._scan("gpt-5.6-sol")[0][3], "transcript-exact")

    def test_unpriced_codex_model_is_still_skipped(self):
        self.assertEqual(self._scan("gpt-unknown"), [])


if __name__ == "__main__":
    unittest.main()

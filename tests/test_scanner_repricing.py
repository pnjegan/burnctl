"""The scanner must price from the exact model ID, and split cache by TTL.

Before 2026-11-16 scanner.compute_cost read config.MODEL_PRICING, a
three-family table with Claude 3-era rates, after normalize_model had already
thrown the model version away. Two consequences:

  1. Opus 4.8 and Opus 5 were billed identically, at 3x the published rate.
  2. A 1-hour cache write (2.00x input) was billed as a 5-minute one (1.25x),
     under-charging it by 1.6x.

These tests pin the fix. They do not touch the DB.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pricing  # noqa: E402
import scanner  # noqa: E402
from config import MODEL_PRICING  # noqa: E402

M = 1_000_000


class TestExactModelWins(unittest.TestCase):
    def test_opus_priced_from_published_rate_not_family_rate(self):
        cost, source = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0, model_raw="claude-opus-5")
        self.assertEqual(source, "transcript-exact")
        self.assertAlmostEqual(cost, 5.00, places=6)
        self.assertEqual(MODEL_PRICING["claude-opus"]["input"], 15.00,
                         "the legacy rate this replaces")

    def test_two_opus_versions_no_longer_cost_the_same(self):
        five, _ = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0, model_raw="claude-opus-5")
        fivefive, _ = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0, model_raw="claude-opus-5-5")
        self.assertNotEqual(five, fivefive)
        self.assertAlmostEqual(five, 5.00, places=6)
        self.assertAlmostEqual(fivefive, 4.00, places=6)

    def test_haiku_is_charged_MORE_not_less(self):
        """The legacy haiku rate under-charged by 4x. Easy to miss."""
        cost, _ = scanner.compute_cost(
            "claude-haiku", M, 0, 0, 0, model_raw="claude-haiku-4-5")
        self.assertAlmostEqual(cost, 1.00, places=6)
        self.assertEqual(MODEL_PRICING["claude-haiku"]["input"], 0.25)
        self.assertGreater(cost, MODEL_PRICING["claude-haiku"]["input"])

    def test_snapshot_dated_model_still_resolves(self):
        cost, source = scanner.compute_cost(
            "claude-haiku", M, 0, 0, 0,
            model_raw="claude-haiku-4-5-20251001")
        self.assertEqual(source, "transcript-exact")
        self.assertAlmostEqual(cost, 1.00, places=6)


class TestCacheTtlSplit(unittest.TestCase):
    def test_one_hour_write_costs_more_than_five_minute(self):
        five, _ = scanner.compute_cost(
            "claude-sonnet", 0, 0, 0, M, model_raw="claude-sonnet-4-6",
            cache_5m=M, cache_1h=0)
        hour, _ = scanner.compute_cost(
            "claude-sonnet", 0, 0, 0, M, model_raw="claude-sonnet-4-6",
            cache_5m=0, cache_1h=M)
        self.assertAlmostEqual(hour / five, 1.6, places=4)

    def test_family_approx_path_cannot_tell_them_apart(self):
        """Proof the family path is TTL-blind, by CALLING it.

        An earlier rewrite asserted this against the pricing table instead of
        through compute_cost, and was shown to pass against a tree where the
        defect was fully live -- it had stopped testing a code path at all. It
        is behavioural again: claude-3-7-sonnet-20250219 names a family but is not one of
        pricing.py's exact ids, so it takes the family table, where a single
        cache_write rate cannot distinguish a 5m write from a 1h one.
        """
        a, sa = scanner.compute_cost("claude-sonnet", 0, 0, 0, M,
                                     model_raw="claude-3-7-sonnet-20250219",
                                     cache_5m=M, cache_1h=0)
        b, sb = scanner.compute_cost("claude-sonnet", 0, 0, 0, M,
                                     model_raw="claude-3-7-sonnet-20250219",
                                     cache_5m=0, cache_1h=M)
        self.assertEqual(sa, "family-approx")
        self.assertEqual(sb, "family-approx")
        self.assertEqual(a, b, "the family path is TTL-blind, by construction")
        self.assertAlmostEqual(
            a, MODEL_PRICING["claude-sonnet"]["cache_write"], places=6)
        # The exact path CAN tell them apart -- 1.6x -- which is what makes the
        # blindness above a real loss of information rather than a non-issue.
        five, _ = scanner.compute_cost("claude-sonnet", 0, 0, 0, M,
                                       model_raw="claude-sonnet-4-6",
                                       cache_5m=M, cache_1h=0)
        hour, _ = scanner.compute_cost("claude-sonnet", 0, 0, 0, M,
                                       model_raw="claude-sonnet-4-6",
                                       cache_5m=0, cache_1h=M)
        self.assertAlmostEqual(hour / five, 1.6, places=4)

    def test_absent_split_is_treated_as_five_minute(self):
        """Older JSONL lines have no cache_creation object."""
        explicit, _ = scanner.compute_cost(
            "claude-sonnet", 0, 0, 0, M, model_raw="claude-sonnet-4-6",
            cache_5m=M, cache_1h=0)
        absent, _ = scanner.compute_cost(
            "claude-sonnet", 0, 0, 0, M, model_raw="claude-sonnet-4-6")
        self.assertAlmostEqual(explicit, absent, places=9)


class TestUnpriceableIsUnknownNotZero(unittest.TestCase):
    """Formerly TestFallbackIsNeverZero. The guarantee it existed to give --
    an unpriced model must never cost 0 -- is kept and still asserted here.

    What changed is the other half. The class previously concluded that because
    0 is wrong, compute_cost must return a NUMBER, and the number was always a
    Sonnet number: normalize_model() answers "claude-sonnet" for anything that
    is not opus or haiku, so a model burnctl could not name was billed at
    Claude-3-era Sonnet rates with cost_source NULL -- indistinguishable from a
    legitimately legacy-priced row. None is the third option the class did not
    consider: not 0, not a guess, SQL NULL once stored.

    Full contract and the analyzer's side of it:
    tests/test_unpriced_is_unknown_not_sonnet.py.
    """

    def test_unpriceable_model_is_unknown_and_says_so(self):
        cost, source = scanner.compute_cost(
            "claude-sonnet", M, 0, 0, 0, model_raw="gpt-5.6-sol")
        self.assertIsNone(cost, "must not invent a figure")
        self.assertEqual(source, "unpriced", "and must name why")
        self.assertNotEqual(cost, 0, "the original guarantee, still held")

    def test_no_model_raw_is_unpriceable(self):
        """No model string is no identity. The family key argument cannot
        rescue it -- normalize_model() produced that key from the same absent
        string."""
        cost, source = scanner.compute_cost("claude-opus", M, 0, 0, 0)
        self.assertIsNone(cost)
        self.assertEqual(source, "unpriced")

    def test_cost_is_a_number_or_an_explicit_unknown_never_zero(self):
        for raw in (None, "", "<synthetic>", "claude-nonesuch-9"):
            with self.subTest(model_raw=raw):
                cost, source = scanner.compute_cost(
                    "claude-sonnet", 1000, 1000, 1000, 1000, model_raw=raw)
                self.assertIsNone(cost)
                self.assertEqual(source, "unpriced")
                self.assertNotEqual(cost, 0)
        for raw in ("claude-opus-5", "claude-haiku-5-5", "claude-fable-5"):
            with self.subTest(model_raw=raw):
                cost, source = scanner.compute_cost(
                    "claude-sonnet", 1000, 1000, 1000, 1000, model_raw=raw)
                self.assertIsInstance(cost, float)
                self.assertGreater(cost, 0)
                self.assertEqual(source, "transcript-exact")


class TestMissingRateTableIsNamedNotSilent(unittest.TestCase):
    """pricing.py must be in package.json `files` or it misses the tarball.

    A hard import would crash every shipped command, so scanner degrades to
    the legacy table. That degradation must be NAMED in cost_source: a tool
    that quietly falls back to a stale rate table is the exact failure this
    whole change set exists to fix.
    """

    def setUp(self):
        self._real = scanner.pricing_table
        scanner.pricing_table = None

    def tearDown(self):
        scanner.pricing_table = self._real

    def test_fallback_reports_the_missing_module(self):
        cost, source = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0, model_raw="claude-opus-5")
        self.assertEqual(source, "legacy-pricing-module-missing")
        self.assertGreater(cost, 0, "must not crash or zero out")

    def test_fallback_never_claims_transcript_accuracy(self):
        _, source = scanner.compute_cost(
            "claude-opus", M, 0, 0, 0, model_raw="claude-opus-5")
        self.assertNotEqual(source, "transcript-exact")
        self.assertIsNotNone(source, "silence is the failure mode")

    def test_pricing_is_in_the_npm_allow_list(self):
        """The real fix. This test is the reason the fallback is temporary."""
        import json
        import os
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(repo, "package.json"), encoding="utf-8") as fh:
            files = json.load(fh)["files"]
        self.assertIn(
            "pricing.py", files,
            "pricing.py is missing from package.json `files`, so it is absent "
            "from the npm tarball and every shipped scan silently reverts to "
            "the stale Claude 3-era rate table. Add it.")


class TestRowCarriesProvenance(unittest.TestCase):
    """model stays a family key; model_exact carries the full ID.

    Every downstream query groups on `model`, so changing it would be a far
    larger blast radius than the cost fix needs.
    """

    def test_family_key_unchanged_for_downstream_queries(self):
        self.assertEqual(scanner.normalize_model("claude-opus-5"),
                         "claude-opus")
        self.assertEqual(scanner.normalize_model("claude-sonnet-4-6"),
                         "claude-sonnet")

    def test_exact_id_available_alongside_it(self):
        self.assertEqual(pricing.normalise_model("claude-opus-5"),
                         "claude-opus-5")

    def test_family_key_and_exact_id_disagree_by_design(self):
        raw = "claude-opus-4-8"
        self.assertNotEqual(scanner.normalize_model(raw),
                            pricing.normalise_model(raw))


if __name__ == "__main__":
    unittest.main()

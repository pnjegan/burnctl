"""rerun-audit: subagent work paid for twice after an auto-compaction.

Every fixture here is synthetic, and that is a finding in itself rather than a
convenience. Measured read-only on this machine 2026-12-12: 74 parent
transcripts, 19 with a compaction, 16 with subagent spawns, and ZERO real
re-run instances. The 7 apparent repeats were all one artifact -- the client
records a spawn twice, once as `type=assistant` with a timestamp and once as
`type=api-request-blob` without one, under the SAME tool_use id. A detector
that fingerprints spawn inputs without deduping on that id reports every spawn
as a duplicate; the naive version produced 4 priced "re-run candidates" where
nothing had been re-run. test_the_double_recording_artifact_is_not_a_rerun is
the regression guard for exactly that, and it is the most important test here.

So these tests prove the detector fires on the shape it claims to detect, and
stays silent on the three shapes that merely resemble it. They do NOT show the
pattern is common -- on this corpus it is not present at all.

Stdlib only; unittest.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rerun_audit  # noqa: E402

T0 = 1796000000  # fixture epoch base


def _iso(ts):
    import datetime
    return datetime.datetime.fromtimestamp(
        ts, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _spawn(ts, tool_id, desc, prompt, rtype="assistant", subagent="general"):
    rec = {
        "type": rtype,
        "uuid": f"u-{tool_id}",
        "message": {"role": "assistant", "content": [{
            "type": "tool_use", "id": tool_id, "name": "Agent",
            "input": {"description": desc, "prompt": prompt,
                      "subagent_type": subagent},
        }]},
    }
    if ts is not None:
        rec["timestamp"] = _iso(ts)
    return rec


def _result(ts, tool_id, text="done", is_error=False):
    """The tool_result for a spawn. Without one the detector cannot know the
    first run succeeded, and correctly refuses to call the repeat a re-run."""
    rec = {"type": "user", "uuid": f"r-{tool_id}",
           "message": {"role": "user", "content": [{
               "type": "tool_result", "tool_use_id": tool_id,
               "content": [{"type": "text", "text": text}],
               "is_error": is_error}]}}
    if ts is not None:
        rec["timestamp"] = _iso(ts)
    return rec


def _compaction(ts, dropped=210660, pre=238558, post=27898):
    rec = {
        "type": "system", "uuid": f"c-{ts}",
        "compactMetadata": {"trigger": "auto", "preTokens": pre,
                            "postTokens": post,
                            "cumulativeDroppedTokens": dropped},
    }
    if ts is not None:
        rec["timestamp"] = _iso(ts)
    return rec


def _usage_rec(ts, model, inp=40000, out=4000, cache_read=0, c5=0):
    return {
        "type": "assistant", "timestamp": _iso(ts),
        "message": {"model": model, "usage": {
            "input_tokens": inp, "output_tokens": out,
            "cache_read_input_tokens": cache_read,
            "cache_creation": {"ephemeral_5m_input_tokens": c5,
                               "ephemeral_1h_input_tokens": 0},
        }},
    }


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="burnctl-rerun-")
        self.proj = os.path.join(self.root, "-Users-someone-proj")
        os.makedirs(self.proj)
        self.sid = "11111111-2222-3333-4444-555555555555"

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write_parent(self, records):
        p = os.path.join(self.proj, self.sid + ".jsonl")
        with open(p, "w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        return p

    def _write_subagent(self, agent_id, records):
        d = os.path.join(self.proj, self.sid, "subagents")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, f"agent-{agent_id}.jsonl")
        with open(p, "w") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        return p


class RerunIsDetectedAndPriced(_Fixture):

    def _build(self, model="claude-opus-5"):
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit the thing", "do the audit"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit the thing", "do the audit"),
        ])
        self._write_subagent("aaa111", [_usage_rec(T0 + 150, model)])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, model)])

    def test_identical_spawn_after_compaction_is_a_rerun(self):
        self._build()
        ev = rerun_audit.scan_for_reruns(days=36500, base=self.root)
        self.assertEqual(len(ev), 1, f"expected exactly one candidate, got {ev}")
        e = ev[0]
        self.assertEqual(e["issues"], 2)
        self.assertEqual(e["compactions_between"], 1)
        self.assertEqual(e["compaction_trigger"], "auto")
        self.assertEqual(e["dropped_tokens"], 210660)

    def test_the_duplicated_work_is_priced_from_the_second_transcript(self):
        self._build()
        e = rerun_audit.scan_for_reruns(days=36500, base=self.root)[0]
        # bbb222 is the transcript starting after the re-issue.
        self.assertEqual(e["agent_id"], "bbb222")
        self.assertEqual(e["attribution"], "nearest-transcript-after-reissue")
        # 40k in + 4k out at opus-5 ($5/$25 per Mtok) = 0.20 + 0.10
        self.assertAlmostEqual(e["duplicate_cost_usd"], 0.30, places=6)
        self.assertEqual(e["duplicate_tokens"], 44000)

    def test_an_unpriceable_model_makes_the_cost_unknown_not_zero(self):
        """Same rule as the scanner: unknown cost is null, never 0."""
        self._build(model="gpt-5.6-sol")
        e = rerun_audit.scan_for_reruns(days=36500, base=self.root)[0]
        self.assertIsNone(e["duplicate_cost_usd"])
        self.assertNotEqual(e["duplicate_cost_usd"], 0)
        self.assertEqual(e["duplicate_tokens"], 44000,
                         "tokens are measured even when dollars are not")

    def test_the_task_tool_name_works_too(self):
        """Claude Code calls it Task; some harnesses call it Agent."""
        recs = [
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ]
        for r in recs:
            c = r.get("message", {}).get("content")
            if c and c[0].get("type") == "tool_use":
                c[0]["name"] = "Task"
        recs.insert(1, _result(T0 + 200, "toolu_A"))
        self._write_parent(recs)
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        self.assertEqual(len(rerun_audit.scan_for_reruns(days=36500, base=self.root)), 1)


class ThingsThatOnlyLookLikeReruns(_Fixture):

    def test_the_double_recording_artifact_is_not_a_rerun(self):
        """THE regression guard. One spawn, recorded twice under one tool_use
        id -- dated as `assistant`, undated as `api-request-blob`. This is what
        every apparent repeat on this machine actually was."""
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _spawn(None, "toolu_A", "audit", "do it", rtype="api-request-blob"),
            _compaction(T0 + 500),
        ])
        self._write_subagent("aaa111", [_usage_rec(T0 + 150, "claude-opus-5")])
        ev = rerun_audit.scan_for_reruns(days=36500, base=self.root)
        self.assertEqual(ev, [], "the same spawn recorded twice is ONE spawn")

    def test_a_dated_second_recording_is_still_one_spawn(self):
        """The strong form of the guard, and the one that actually bites.

        In the artifact as it appears on this machine the second copy is
        undated, so the "cannot order an undated spawn" rule happens to
        suppress it -- the previous test passes even WITHOUT the tool_id dedupe,
        for the wrong reason. Nothing guarantees the second copy stays undated.
        Here it carries a timestamp, so only deduping on tool_use id can tell
        one spawn from two, and a false "re-run" would otherwise be priced.
        """
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            # Same tool_use id => same spawn, replayed into the log late.
            _spawn(T0 + 900, "toolu_A", "audit", "do it",
                   rtype="api-request-blob"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        ev = rerun_audit.scan_for_reruns(days=36500, base=self.root)
        self.assertEqual(
            ev, [],
            "one tool_use id is one spawn, however many times it is logged")

    def test_dedupe_keeps_the_dated_copy(self):
        """Order must not matter: blob first, assistant second, still one spawn
        and it must keep the timestamp or it can never be ordered."""
        p = self._write_parent([
            _spawn(None, "toolu_A", "audit", "do it", rtype="api-request-blob"),
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
        ])
        _c, spawns = rerun_audit.read_parent(p, None)
        self.assertEqual(len(spawns), 1)
        self.assertIsNotNone(spawns[0]["ts"],
                             "dedupe dropped the only dated copy")

    def test_a_repeat_with_no_compaction_between_is_control_not_a_finding(self):
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
            _compaction(T0 + 2000),   # after both, so not between
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        self.assertEqual(rerun_audit.scan_for_reruns(days=36500, base=self.root), [])

    def test_two_different_spawns_are_not_a_rerun(self):
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit the thing", "do the audit"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "something else", "different work"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        self.assertEqual(rerun_audit.scan_for_reruns(days=36500, base=self.root), [])

    def test_a_subagent_transcript_is_never_read_as_a_parent(self):
        self._write_parent([_compaction(T0 + 500)])
        self._write_subagent("aaa111", [
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 150, "toolu_A"),
            _compaction(T0 + 300),
            _spawn(T0 + 400, "toolu_B", "audit", "do it"),
            _usage_rec(T0 + 450, "claude-opus-5"),
        ])
        self.assertEqual(rerun_audit.scan_for_reruns(days=36500, base=self.root), [])


class FingerprintIsSafeAndStable(unittest.TestCase):

    def test_the_prompt_never_leaves_the_fingerprint(self):
        secret = "patient 12345 has condition X"
        fp = rerun_audit.spawn_fingerprint(
            {"description": "d", "prompt": secret, "subagent_type": "s"})
        self.assertNotIn("patient", fp)
        self.assertNotIn("12345", fp)
        self.assertEqual(len(fp), 16)

    def test_one_character_of_prompt_changes_the_fingerprint(self):
        a = rerun_audit.spawn_fingerprint({"description": "d", "prompt": "x"})
        b = rerun_audit.spawn_fingerprint({"description": "d", "prompt": "y"})
        self.assertNotEqual(a, b)

    def test_an_empty_spawn_input_has_no_fingerprint(self):
        self.assertIsNone(rerun_audit.spawn_fingerprint({}))
        self.assertIsNone(rerun_audit.spawn_fingerprint(None))



class TheChainFromDetectionToProof(unittest.TestCase):
    """detect -> waste_event -> fix-rules rule -> fix-scoreboard baseline.

    The mission for this feature was "add a fix-rules entry proved by
    fix-scoreboard", and every link in that chain is a place where a new
    pattern_type is silently dropped rather than erroring:

      fix_tracker.capture_baseline builds its per-pattern counts from a
      hardcoded dict and an if/elif chain, so an unlisted pattern lands only in
      "total" -- and _pattern_scoped_delta then returns (None, None, None), so
      fix-scoreboard can never show a verdict for it.

      fix_rules only emits a section for a pattern_type that has a template.

    So this is not ceremony: without these two registrations the detector would
    work and the product would still be unable to prove anything about it.
    """

    def setUp(self):
        import db
        self.tmp = tempfile.mkdtemp(prefix="burnctl-rerun-chain-")
        self._orig = db.DB_PATH
        db.DB_PATH = os.path.join(self.tmp, "data", "usage.db")
        db.init_db()
        self.conn = db.get_conn()
        self.now = int(__import__("time").time())
        self.conn.execute(
            "INSERT INTO sessions (session_id, timestamp, project, account, "
            "model, input_tokens, output_tokens, cache_read_tokens, "
            "cache_creation_tokens, cost_usd, cost_source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("sess-1", self.now - 100, "alpha", "personal_max",
             "claude-opus", 40000, 4000, 0, 0, 0.30, "transcript-exact"))
        self.conn.commit()
        self.db_path = db.DB_PATH

    def tearDown(self):
        import db
        try:
            self.conn.close()
        except Exception:
            pass
        db.DB_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _insert_event(self, cost=0.30):
        from db import insert_waste_event
        insert_waste_event(
            self.conn, "sess-1", "alpha", "personal_max",
            "rerun_after_compaction", "medium", 2, cost,
            {"fingerprint": "deadbeefdeadbeef", "issues": 2,
             "dropped_tokens": 210660, "attribution": "test"})
        self.conn.commit()

    def test_fix_rules_emits_a_rule_for_this_pattern(self):
        import fix_rules
        self._insert_event()
        out = fix_rules.generate_claude_md_rules(db_path=self.db_path)
        self.assertIn("Don't pay twice for subagent work", out)
        self.assertIn("auto-compaction", out)

    def test_fix_rules_stays_silent_when_the_pattern_is_absent(self):
        """fix-rules' whole promise is "only patterns that appear in YOUR DB".
        A template that emits unconditionally would be the generic advice the
        module exists to avoid."""
        import fix_rules
        out = fix_rules.generate_claude_md_rules(db_path=self.db_path)
        self.assertNotIn("Don't pay twice for subagent work", out)

    def test_the_baseline_counts_it_so_the_scoreboard_can_prove_it(self):
        import fix_tracker
        self._insert_event()
        baseline = fix_tracker.capture_baseline(self.conn, "alpha")
        waste = baseline.get("waste_events") or {}
        self.assertIn("rerun_after_compaction", waste,
                      "unlisted patterns reach 'total' only, and then "
                      "_pattern_scoped_delta can never score them")
        self.assertEqual(waste["rerun_after_compaction"], 1)

    def test_the_scoreboard_can_score_a_before_and_after(self):
        import fix_tracker
        self._insert_event()
        before = fix_tracker.capture_baseline(self.conn, "alpha")
        # The fix worked: no more re-runs in the current window.
        self.conn.execute("DELETE FROM waste_events")
        self.conn.commit()
        after = fix_tracker.capture_baseline(self.conn, "alpha")
        pb, pa, pct = fix_tracker._pattern_scoped_delta(
            "rerun_after_compaction", before, after)
        self.assertEqual((pb, pa), (1, 0))
        self.assertEqual(pct, -100.0, "a fix that removed the pattern reads -100%")

    def test_an_unknown_rerun_cost_is_stored_as_null_not_zero(self):
        """Consistent with the scanner: an unpriceable model has no cost, and
        0 would understate the waste this pattern is meant to price."""
        self._insert_event(cost=None)
        row = self.conn.execute(
            "SELECT token_cost FROM waste_events "
            "WHERE pattern_type = 'rerun_after_compaction'").fetchone()
        self.assertIsNone(row[0])

    def test_the_detector_feeds_detect_all(self):
        """The wiring itself: a detected event becomes a waste_events row."""
        import waste_patterns, rerun_audit
        orig = rerun_audit.scan_for_reruns
        rerun_audit.scan_for_reruns = lambda days=30, base=None: [{
            "session_id": "sess-1", "fingerprint": "deadbeefdeadbeef",
            "issues": 2, "compactions_between": 1, "dropped_tokens": 210660,
            "compaction_trigger": "auto", "duplicate_tokens": 44000,
            "duplicate_cost_usd": 0.30, "attribution": "test",
            "cost_partial": False, "earlier_outcomes": ["ok"],
            "control_repeats_without_compaction": 0,
            "control_repeats_total": 0, "retries_excluded_total": 0,
        }]
        try:
            waste_patterns.detect_all(self.conn)
        finally:
            rerun_audit.scan_for_reruns = orig
        row = self.conn.execute(
            "SELECT pattern_type, token_cost, detail_json FROM waste_events "
            "WHERE pattern_type = 'rerun_after_compaction'").fetchone()
        self.assertIsNotNone(row, "detect_all did not record the re-run")
        self.assertAlmostEqual(row[1], 0.30, places=4)
        self.assertNotIn("prompt", row[2],
                         "the spawn prompt must never be stored")

class FalsePositivesAnAdversarialReviewFound(_Fixture):
    """Each test here reproduces a way this detector told a user they had
    wasted money when they had not. All four were built from scratch by an
    independent review of the first version and all four fired, one of them
    overstating by roughly five orders of magnitude.

    They are the reason the detector now reads tool_results, refuses ambiguous
    attribution, and drops unmeasured candidates. Without these tests those
    guards look like over-caution and the next change will remove them.
    """

    def test_an_unrelated_concurrent_subagent_is_not_priced_as_the_rerun(self):
        """The worst one: $25.00 reported for $0.00046 of work.

        A cheap re-run is re-issued, and one second later an unrelated
        expensive agent starts. "Earliest transcript after the re-issue" picked
        the expensive one and printed its whole cost under the cheap spawn's
        label. Two candidates inside the window can no longer be told apart by
        time, so neither is priced.
        """
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "cheap audit", "do the audit"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "cheap audit", "do the audit"),
        ])
        # The real re-run: tiny.
        self._write_subagent("cheap1", [
            _usage_rec(T0 + 950, "claude-haiku-5-5", inp=2000, out=1000)])
        # An unrelated reviewer, one second later: enormous.
        self._write_subagent("huge01", [
            _usage_rec(T0 + 951, "claude-opus-5", inp=4000000, out=200000)])
        ev = rerun_audit.scan_for_reruns(days=36500, base=self.root)
        for e in ev:
            self.assertIsNone(
                e["duplicate_cost_usd"],
                "two candidates in the window must not be priced at all")
            self.assertIn("ambiguous", e["attribution"])
            self.assertNotEqual(e["duplicate_tokens"], 4200000,
                                "the unrelated agent's tokens were attributed")

    def test_a_failed_first_run_is_a_retry_not_work_paid_for_twice(self):
        """Re-issuing an identical prompt is the normal response to a failure,
        and then the second run is the ONLY run. The detector used to read
        tool_use blocks only, so it never saw is_error."""
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A", text="boom", is_error=True),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        self.assertEqual(
            rerun_audit.scan_for_reruns(days=36500, base=self.root), [],
            "a retry after an error is not a re-run")

    def test_an_interrupted_first_run_is_a_retry(self):
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A",
                    text="[Request interrupted by user]"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        self.assertEqual(
            rerun_audit.scan_for_reruns(days=36500, base=self.root), [])

    def test_a_first_run_with_no_result_at_all_is_not_a_finding(self):
        """Nothing in the transcript says the first spawn ever returned, so
        there is no basis for claiming its result was paid for and lost."""
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        self.assertEqual(
            rerun_audit.scan_for_reruns(days=36500, base=self.root), [])

    def test_a_candidate_with_no_measurable_transcript_is_not_recorded(self):
        """The floor read `if tokens and tokens < MIN`, and 0 is falsy, so a
        pruned transcript passed through with no tokens, no cost, and was
        written to waste_events as a finding."""
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        # No subagent transcripts on disk at all.
        self.assertEqual(
            rerun_audit.scan_for_reruns(days=36500, base=self.root), [],
            "a finding with nothing measured is not a finding")

    def test_a_tiny_rerun_is_below_the_noise_floor(self):
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [
            _usage_rec(T0 + 950, "claude-opus-5", inp=10, out=5)])
        self.assertEqual(
            rerun_audit.scan_for_reruns(days=36500, base=self.root), [])

    def test_deliberate_repetition_is_still_reported_but_never_as_proven(self):
        """A /loop or a scheduled task produces the positive shape exactly, and
        the transcript cannot distinguish it from waste. So it IS reported --
        suppressing it would hide real re-runs -- but the event must carry the
        counts that let an operator see the control is uninformative, and this
        repo ships /loop and loop_driver.py, so the case is not hypothetical.
        """
        recs = []
        for i, tid in enumerate(("t1", "t2", "t3")):
            recs.append(_compaction(T0 + 400 + i * 1000))
            recs.append(_spawn(T0 + 500 + i * 1000, tid, "nightly", "same job"))
            recs.append(_result(T0 + 600 + i * 1000, tid))
        self._write_parent(recs)
        self._write_subagent("aaa111", [_usage_rec(T0 + 1600, "claude-opus-5")])
        ev = rerun_audit.scan_for_reruns(days=36500, base=self.root)
        self.assertTrue(ev, "a deliberate repeat still looks like a re-run")
        e = ev[0]
        self.assertEqual(e["control_repeats_without_compaction"], 0)
        self.assertIn("control_repeats_total", e)
        self.assertIn("retries_excluded_total", e)

    def test_an_undated_compaction_is_not_counted_as_reassurance(self):
        """control is read as evidence against the pattern, so a repeat that
        might straddle an undated compaction must not be counted there. It is
        unknown, not clean."""
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _compaction(None),          # undated: cannot be placed
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        p = os.path.join(self.proj, self.sid + ".jsonl")
        comps, spawns = rerun_audit.read_parent(p, None)
        across, control, retries = rerun_audit.find_reruns(comps, spawns)
        self.assertEqual(control, [],
                         "an unplaceable compaction is not reassurance")
        self.assertEqual(across, [], "nor is it a finding")

    def test_a_partly_unpriced_transcript_is_marked_partial(self):
        """cost_partial was computed and then dropped, so a dollar figure
        covering 10% of the tokens printed beside it carried no marker."""
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [
            _usage_rec(T0 + 950, "claude-opus-5", inp=10000, out=1000),
            _usage_rec(T0 + 960, "gpt-5.6-sol", inp=90000, out=9000),
        ])
        e = rerun_audit.scan_for_reruns(days=36500, base=self.root)[0]
        self.assertTrue(e["cost_partial"],
                        "a figure covering part of the tokens must say so")
        self.assertIsNotNone(e["duplicate_cost_usd"])


class NothingUserIdentifyingEscapes(_Fixture):
    """run_rerun_audit's docstring promised "no prompts, no paths" while
    printing the spawn description verbatim. A review printed an absolute path
    and a plausible PII string straight out of that field."""

    def test_a_pathlike_description_is_not_printed(self):
        label = rerun_audit._safe_label("/Users/alice/carelink/.env")
        self.assertNotIn("/Users", label)
        self.assertNotIn(".env", label)

    def test_digit_runs_that_could_be_identifiers_are_dropped(self):
        label = rerun_audit._safe_label("Decrypt SSN 123456789 for alice@x.com")
        self.assertNotIn("123456789", label)
        self.assertNotIn("alice@x.com", label)
        self.assertIn("Decrypt", label, "ordinary words survive")

    def test_an_event_carries_no_source_path_and_no_prompt(self):
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "SECRETPROMPTTOKEN"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "SECRETPROMPTTOKEN"),
        ])
        self._write_subagent("bbb222", [_usage_rec(T0 + 950, "claude-opus-5")])
        ev = rerun_audit.scan_for_reruns(days=36500, base=self.root)
        blob = json.dumps(ev)
        self.assertNotIn("SECRETPROMPTTOKEN", blob)
        self.assertNotIn(self.root, blob,
                         "a caller json.dumps()ing this must not leak paths")
        self.assertNotIn("source_path", blob)


class TheRendererNeverPrintsZeroForUnknown(_Fixture):

    def test_an_all_unknown_set_has_no_dollar_total(self):
        """`sum(priced)` of an empty list is 0, so the summary printed
        "duplicate cost $0.0000, 1 unknown" -- the exact unknown-as-zero
        mistake this module exists to refuse."""
        import contextlib, io as _io
        self._write_parent([
            _spawn(T0 + 100, "toolu_A", "audit", "do it"),
            _result(T0 + 200, "toolu_A"),
            _compaction(T0 + 500),
            _spawn(T0 + 900, "toolu_B", "audit", "do it"),
        ])
        self._write_subagent("bbb222", [
            _usage_rec(T0 + 950, "gpt-5.6-sol", inp=40000, out=4000)])
        buf = _io.StringIO()
        with contextlib.redirect_stdout(buf):
            rerun_audit.run_rerun_audit(days=36500, base=self.root)
        out = buf.getvalue()
        self.assertIn("unknown", out)
        self.assertNotIn("$0.0000", out)
        self.assertIn("ESTIMATE", out, "the attribution must be stated")
        self.assertIn("not reassurance", out, "the control caveat must appear")


if __name__ == "__main__":
    unittest.main()

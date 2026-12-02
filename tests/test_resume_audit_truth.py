"""`burnctl resume-audit` reports what the transcripts actually show.

Audit BURNCTL-STATE-2026-12-01 sections D3-D7 found six separate ways the
command stated more than its data supports:

  a. every flagged session was labelled project "subagents" -- the literal
     directory name -- discarding both the real project (two levels up) and
     the agent identity (the filename).
  b. cost used one hardcoded SONNET_INPUT_PER_TOKEN = 3.0/1e6, which is no
     current Sonnet rate; 2 of the 4 costed sessions had actually run Haiku
     5.5 at $0.10/M, a 30x overstatement.
  c. the cost gate (<0.30) was stricter than the flag gate (<0.50), so 9 of
     13 sessions were flagged "high" and costed at exactly $0.0000.
  d. the "Fixes" block printed the update and interceptor advice
     unconditionally, contradicting version_check.py's own policy, and
     advised "/clear instead of --resume" for sessions that are never
     resumed.
  e. the per-session signal claimed "rebuilding context on pause" for
     subagent runs that no human ever paused or resumed.
  f. the summary never said that every flagged session was a subagent.

Fixtures are real JSONL laid out the way Claude Code writes it, under a temp
HOME. Expected costs are computed from pricing.py in the test, never written
as literals.
"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import pricing  # noqa: E402
import resume_audit  # noqa: E402

PARENT = "03849805-d053-4c4c-a484-a08b4297ef3f"
SUB_LOW = "agent-adaf8e1e985066bf6"     # hit rate 0.18 -> was costed
SUB_BAND = "agent-ac45f0580d11b2c33"    # hit rate 0.33 -> was costed $0.0000
SUB_UNPRICED = "agent-a99e0da96215020"  # model not in the price table
MAIN_MISS = "5e636417-f843-4110-b470-c3e428a39cc1"   # signal 2, has cache writes
MAIN_NOCACHE = "2c538449-a30c-41a4-a634-1ad18730757d"  # signal 2, no cache writes


def _rec(model, input_t=0, output_t=0, cache_read=0, cache_5m=0, cache_1h=0):
    return {
        "type": "assistant",
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "message": {
            "model": model,
            "usage": {
                "input_tokens": input_t,
                "output_tokens": output_t,
                "cache_read_input_tokens": cache_read,
                "cache_creation": {
                    "ephemeral_5m_input_tokens": cache_5m,
                    "ephemeral_1h_input_tokens": cache_1h,
                },
            },
        },
    }


def _write(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        for r in records:
            fh.write(json.dumps(r) + "\n")


def _build_home():
    """A temp HOME holding five sessions: three subagent transcripts under
    <project>/<parent-uuid>/subagents/, and two main transcripts."""
    home = tempfile.mkdtemp(prefix="resume-audit-")
    proj = os.path.join(home, ".claude", "projects", "-root-projects-burnctl")
    other = os.path.join(home, ".claude", "projects", "-root-projects-dailymanna")

    # 5m TTL throughout, hit rate 20000/111000 = 18% -> signal 1, Haiku.
    _write(os.path.join(proj, PARENT, "subagents", SUB_LOW + ".jsonl"),
           [_rec("claude-haiku-5-5", input_t=500, cache_read=10000, cache_5m=45000),
            _rec("claude-haiku-5-5", input_t=500, cache_read=10000, cache_5m=45000)])

    # hit rate 45000/136000 = 33%: inside the old 0.30-0.50 dead band.
    _write(os.path.join(proj, PARENT, "subagents", SUB_BAND + ".jsonl"),
           [_rec("claude-sonnet-5-5", input_t=500, cache_read=22500, cache_5m=45000),
            _rec("claude-sonnet-5-5", input_t=500, cache_read=22500, cache_5m=45000)])

    # A model burnctl cannot price: must still be flagged, and must say why
    # it carries no figure.
    _write(os.path.join(other, PARENT, "subagents", SUB_UNPRICED + ".jsonl"),
           [_rec("claude-imaginary-9", input_t=500, cache_read=10000, cache_5m=45000),
            _rec("claude-imaginary-9", input_t=500, cache_read=10000, cache_5m=45000)])

    # Main session, 1h TTL, hit rate 1000/71000 = 1.4% -> signal 2 only.
    _write(os.path.join(other, MAIN_MISS + ".jsonl"),
           [_rec("claude-sonnet-5-5", input_t=10000, cache_read=500, cache_1h=25000),
            _rec("claude-sonnet-5-5", input_t=10000, cache_read=500, cache_1h=25000)])

    # Main session with NO cache creation at all -> nothing to price.
    _write(os.path.join(other, MAIN_NOCACHE + ".jsonl"),
           [_rec("claude-sonnet-5-5", input_t=10000, cache_read=500),
            _rec("claude-sonnet-5-5", input_t=10000, cache_read=500)])
    return home


class ResumeAuditTruth(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.home = _build_home()
        cls._orig_home = os.environ.get("HOME")
        os.environ["HOME"] = cls.home
        sessions = resume_audit.scan_jsonl_for_cache_health(30)
        cls.busted, cls.healthy = resume_audit.analyze_cache_health(sessions)
        cls.by_id = {e["session_id"]: e for e in cls.busted}

    @classmethod
    def tearDownClass(cls):
        if cls._orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = cls._orig_home
        shutil.rmtree(cls.home, ignore_errors=True)

    def _render(self):
        import io
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            resume_audit.run_resume_audit(30)
        return buf.getvalue()

    # ---- a. real project, shown as a subagent, with its agent id ----------
    def test_subagent_labelled_with_real_project_and_agent_id(self):
        self.assertEqual(len(self.busted), 5, [e["session_id"] for e in self.busted])
        for e in self.busted:
            self.assertNotEqual(e["project"], "subagents", e)
        sub = self.by_id[SUB_LOW]
        self.assertEqual(sub["project"], "burnctl")
        self.assertTrue(sub["is_subagent"])
        self.assertEqual(sub["agent_id"], SUB_LOW)
        main = self.by_id[MAIN_MISS]
        self.assertEqual(main["project"], "dailymanna")
        self.assertFalse(main["is_subagent"])
        self.assertIsNone(main["agent_id"])
        out = self._render()
        self.assertNotIn("subagents", out)
        self.assertIn(SUB_LOW, out)        # the full agent id, not truncated
        self.assertIn("burnctl", out)

    # ---- b. cost from pricing.py and the recorded model ------------------
    def test_cost_uses_pricing_table_and_recorded_model(self):
        self.assertFalse(hasattr(resume_audit, "SONNET_INPUT_PER_TOKEN"))
        self.assertNotIn("3.0 / 1_000_000", open(
            os.path.join(REPO, "resume_audit.py")).read())
        sub = self.by_id[SUB_LOW]
        self.assertEqual(sub["models"], {"claude-haiku-5-5": 90000})
        # Expected = the premium billed for CREATING those cache entries over
        # reading the same tokens back, at published Haiku 5.5 rates.
        rate = (pricing.cache_write_rate("claude-haiku-5-5", "5m")
                - pricing.cache_read_rate("claude-haiku-5-5"))
        self.assertAlmostEqual(sub["extra_cost_usd"], 90000 / 1e6 * rate, places=6)
        # The old constant would have charged the 3.0/M Sonnet-4-6 rate.
        self.assertLess(sub["extra_cost_usd"], 90000 / 1e6 * 3.0)

    # ---- c. no flagged session is silently costed at zero ----------------
    def test_every_flagged_session_is_costed_or_explained(self):
        band = self.by_id[SUB_BAND]
        self.assertGreater(band["extra_cost_usd"], 0,
                           "a session flagged high must not cost exactly 0")
        unpriced = self.by_id[SUB_UNPRICED]
        self.assertIsNone(unpriced["extra_cost_usd"])
        self.assertIn("imaginary", unpriced["cost_note"])
        nocache = self.by_id[MAIN_NOCACHE]
        self.assertEqual(nocache["extra_cost_usd"], 0.0)
        self.assertTrue(nocache["cost_note"], "zero needs a stated reason")
        out = self._render()
        self.assertNotIn("$0.0000", out)
        for e in self.busted:
            self.assertTrue(e["extra_cost_usd"] or e["cost_note"], e)

    # ---- d. the Fixes block only when it applies -------------------------
    def test_fix_lines_follow_version_check_policy(self):
        clean = resume_audit.fix_lines(version="2.1.333", severity=None,
                                       interceptor_installed=False,
                                       flagged_main=0)
        joined = " ".join(clean)
        self.assertNotIn("npm update", joined)
        self.assertNotIn("cache-fix", joined)
        self.assertNotIn("--resume", joined)
        self.assertIn("version-check", joined)

        bad = " ".join(resume_audit.fix_lines(
            version="2.1.118", severity="critical",
            interceptor_installed=False, flagged_main=0))
        self.assertIn("npm update", bad)
        self.assertIn("cache-fix", bad)

        undetected = " ".join(resume_audit.fix_lines(
            version=None, severity=None, interceptor_installed=False,
            flagged_main=0))
        self.assertIn("npm update", undetected)
        self.assertIn("cache-fix", undetected)

        with_main = " ".join(resume_audit.fix_lines(
            version="2.1.333", severity=None, interceptor_installed=False,
            flagged_main=2))
        self.assertIn("--resume", with_main)

        installed = " ".join(resume_audit.fix_lines(
            version="2.1.118", severity="critical",
            interceptor_installed=True, flagged_main=0))
        self.assertNotIn("github.com/cnighswonger", installed)

    # ---- e. no unsupported "pause" claim for a subagent ------------------
    def test_no_pause_claim_for_subagent_sessions(self):
        for sid in (SUB_LOW, SUB_BAND, SUB_UNPRICED):
            for sig in self.by_id[sid]["signals"]:
                self.assertNotIn("pause", sig.lower(), sig)
        self.assertNotIn("rebuilding context on pause", self._render())

    # ---- f. summary splits subagent from main ----------------------------
    def test_summary_reports_subagent_vs_main(self):
        out = self._render()
        self.assertIn("3 subagent", out)
        self.assertIn("2 main", out)
        # daily_qa.py parses this line: it must keep matching.
        import re
        self.assertRegex(
            out, r"(\d+)\s+session\(s\) with cache-bust signals \(of (\d+) analyzed\)")
        import daily_qa
        verdict, evidence = daily_qa.score_resume_audit(0, out)
        self.assertIn("/5", evidence)


if __name__ == "__main__":
    unittest.main()

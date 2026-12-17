"""An unknown cost is never a saving, never free budget, and never a crash.

A request whose model burnctl cannot price is stored with cost_usd NULL. SQL's
SUM() skips NULLs (and COALESCE turns an all-NULL sum into 0), so every reader
that forgot to ask "were any of these unknown?" saw spending drop to zero:

  * fix_tracker reported a drop in cost, i.e. a fix that worked;
  * loop_driver saw nothing spent, i.e. a dollar limit that never bound;
  * realstory, the story cards and subagent-audit formatted None and crashed.

Every database here is disposable. The CLI runs in a subprocess with HOME and
BURNCTL_DB both pointing into a temp directory.

Stdlib only; unittest.
"""
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

import db  # noqa: E402
import fix_scoreboard  # noqa: E402
import fix_tracker  # noqa: E402
import loop_driver  # noqa: E402
import subagent_audit  # noqa: E402

DAY = 86400
PROJECT = "Proj"


class DisposableDB(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="burnctl-f3b-")
        self.addCleanup(self._tmp.cleanup)
        self.path = os.path.join(self._tmp.name, "usage.db")
        patches = (mock.patch.dict(os.environ, {"BURNCTL_DB": self.path,
                                                "HOME": self._tmp.name}),
                   mock.patch.object(db, "DB_PATH", self.path))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        db.init_db()
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.addCleanup(self.conn.close)
        self.now = int(time.time())
        self._n = 0

    def add(self, cost, age, session=None, n=1, sub=0, parent=None,
            account="acct", project=PROJECT):
        """n requests, `age` seconds old, each costing `cost` (None = unknown)."""
        for _ in range(n):
            self._n += 1
            self.conn.execute(
                "INSERT INTO sessions (session_id, timestamp, project, account, "
                "model, input_tokens, output_tokens, cache_read_tokens, "
                "cache_creation_tokens, cost_usd, is_subagent, "
                "parent_session_id, cost_source) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (session or f"s{self._n}", self.now - age - self._n, project,
                 account, "claude-sonnet", 1000, 500, 2000, 100, cost, sub,
                 parent, "unpriced" if cost is None else "transcript-exact"))
        self.conn.commit()

    def clear(self):
        self.conn.execute("DELETE FROM sessions")
        self.conn.commit()

    def set_plan(self, plan):
        self.conn.execute(
            "INSERT OR REPLACE INTO accounts (account_id, label, plan, "
            "monthly_cost_usd, active) VALUES ('acct', 'Acct', ?, 100, 1)",
            (plan,))
        self.conn.commit()

    def cli(self, *args):
        env = {"HOME": self._tmp.name, "BURNCTL_DB": self.path,
               "PATH": os.environ.get("PATH", ""), "PYTHONIOENCODING": "utf-8",
               "PYTHONDONTWRITEBYTECODE": "1"}
        p = subprocess.run([sys.executable, os.path.join(REPO, "cli.py"), *args],
                           env=env, cwd=self._tmp.name, capture_output=True,
                           text=True, timeout=120)
        self.assertNotIn("Traceback", p.stderr, p.stderr)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return p.stdout


# ── 1. fix results ───────────────────────────────────────────────────────────

class FixComparison(DisposableDB):
    """Ten requests before the fix, ten after. Only the costs vary."""

    FIX_AGE = 3 * DAY

    def make_fix(self, before, after, plan="api"):
        self.set_plan(plan)
        for c in before:
            self.add(c, self.FIX_AGE + DAY)
        # Snapshot first, as record_fix() does, then date the fix 3 days back.
        baseline = fix_tracker.capture_baseline(self.conn, PROJECT)
        fix_id = db.insert_fix(self.conn, PROJECT, "floundering", "t",
                               "claude_md", "d", baseline)
        self.conn.execute("UPDATE fixes SET created_at=?, status='measuring' "
                          "WHERE id=?", (self.now - self.FIX_AGE, fix_id))
        self.conn.commit()
        for c in after:
            self.add(c, DAY)
        return fix_id

    CASES = {
        "every row unknown": ([None] * 10, [None] * 10),
        "unknown after the fix": ([1.0] * 10, [None] * 10),
        "unknown before the fix": ([None] * 10, [1.0] * 10),
        "one unknown row after": ([1.0] * 10, [1.0] * 9 + [None]),
        "one unknown row before": ([1.0] * 9 + [None], [0.1] * 10),
    }

    def test_any_unknown_cost_cannot_be_compared(self):
        for plan in ("api", "max"):
            for name, (before, after) in self.CASES.items():
                with self.subTest(plan=plan, case=name):
                    self.clear()
                    fid = self.make_fix(before, after, plan)
                    delta, verdict, _ = fix_tracker.compute_delta(self.conn, fid)
                    self.assertEqual(delta["plan_type"], plan)
                    self.assertEqual(verdict, "cannot_compare")
                    self.assertIsNone(delta["api_equivalent_savings_monthly"])
                    for key in ("cost_usd", "avg_cost_per_session"):
                        self.assertIsNone(delta[key]["pct_change"], key)
                        self.assertEqual(delta[key]["before"] is None,
                                         None in before, key)
                        self.assertEqual(delta[key]["after"] is None,
                                         None in after, key)

    def test_known_costs_still_compare(self):
        fid = self.make_fix([1.0] * 10, [0.25] * 10)
        delta, verdict, _ = fix_tracker.compute_delta(self.conn, fid)
        self.assertEqual(verdict, "improving")
        self.assertEqual(delta["cost_usd"],
                         {"before": 10.0, "after": 2.5, "pct_change": -75.0})
        self.assertGreater(delta["api_equivalent_savings_monthly"], 0)

    def test_fewer_waste_events_do_not_turn_unknown_cost_into_a_win(self):
        # cost_outlier events are derived from cost, so they vanish when costs
        # go unknown; the waste total then "improves" for no real reason.
        fid = self.make_fix([1.0] * 10, [None] * 10, "max")
        base = json.loads(db.get_fix(self.conn, fid)["baseline_json"])
        base["waste_events"].update(cost_outliers=5, total=5)
        self.conn.execute("UPDATE fixes SET baseline_json=? WHERE id=?",
                          (json.dumps(base), fid))
        delta, verdict, _ = fix_tracker.compute_delta(self.conn, fid)
        self.assertEqual(delta["waste_events"]["pct_change"], -100.0)
        self.assertEqual(verdict, "cannot_compare")

    def test_snapshots_taken_before_this_fix_are_checked_against_the_rows(self):
        # Stored snapshots have no unpriced count. The rows still do.
        for side, (before, after) in (("before", ([None] * 10, [1.0] * 10)),
                                      ("after", ([1.0] * 10, [None] * 10))):
            with self.subTest(unknown=side):
                self.clear()
                fid = self.make_fix(before, after)
                base = json.loads(db.get_fix(self.conn, fid)["baseline_json"])
                base.pop("unpriced_rows", None)
                self.conn.execute("UPDATE fixes SET baseline_json=? WHERE id=?",
                                  (json.dumps(base), fid))
                current = fix_tracker.capture_baseline(
                    self.conn, PROJECT, since_override=self.now - self.FIX_AGE)
                current.pop("unpriced_rows", None)
                _, verdict, _ = fix_tracker.compute_delta(
                    self.conn, fid, current=current)
                self.assertEqual(verdict, "cannot_compare")

    def test_measure_stores_null_and_never_confirms(self):
        fid = self.make_fix([1.0] * 10, [None] * 10)
        _, verdict, _ = fix_tracker.measure_fix(self.conn, fid)
        self.assertEqual(verdict, "cannot_compare")
        m = db.get_latest_fix_measurement(self.conn, fid)
        self.assertEqual(m["verdict"], "cannot_compare")
        self.assertIsNone(json.loads(m["delta_json"])["cost_usd"]["after"])
        self.assertEqual(db.get_fix(self.conn, fid)["status"], "measuring")

    def test_web_response_does_not_say_zero(self):
        # server._serve_json encodes exactly this way.
        fid = self.make_fix([1.0] * 10, [None] * 10)
        delta, _, _ = fix_tracker.measure_fix(self.conn, fid)
        sent = json.loads(json.dumps(delta, default=str))
        self.assertEqual(sent["cost_usd"]["after"], "unknown")
        self.assertEqual(sent["api_equivalent_savings_monthly"], "unknown")

    def test_measure_command_says_cannot_compare(self):
        for plan in ("api", "max"):
            for name, (before, after) in self.CASES.items():
                with self.subTest(plan=plan, case=name):
                    self.clear()
                    fid = self.make_fix(before, after, plan)
                    out = self.cli("measure", str(fid))
                    self.assertIn("Verdict: CANNOT COMPARE", out)
                    self.assertIn("cannot compare", out.split("Share card:")[1])
                    self.assertIn("$unknown", out)
                    self.assertNotIn("-100%", out)
                    self.assertNotIn("$0.00", out)
                    self.assertNotIn("IMPROVING", out)

    def test_measurements_stored_before_this_fix_are_not_shown_as_savings(self):
        # What the old code left behind: an unknown "after" read as free, so
        # the fix was stored as improving and promoted to confirmed.
        for unknown_side, (before, after) in (
                ("after", ([1.0] * 10, [None] * 10)),
                ("before", ([0.5] * 5 + [None] * 5, [0.1] * 10))):
            with self.subTest(unknown=unknown_side):
                self.clear()
                fid = self.store_old_measurement(before, after)
                fix = fix_tracker.fix_with_latest(self.conn, fid)
                listed = [f for f in fix_tracker.all_fixes_with_latest(self.conn)
                          if f["id"] == fid][0]
                for shown in (fix, listed):
                    self.assertEqual(shown["status"], "measuring")
                    self.assertEqual(shown["latest"]["verdict"], "cannot_compare")
                    self.assertIsNone(
                        shown["latest"]["delta"]["api_equivalent_savings_monthly"])
                card = fix_tracker.build_share_card(
                    db.get_fix(self.conn, fid),
                    db.get_latest_fix_measurement(self.conn, fid))
                self.assertIn("cannot compare", card)
                self.assertNotIn("savings", card)
                self.assertNotIn("$0.00", self.cli("fixes"))
                story = self.cli("realstory", "--project", PROJECT)
                self.assertIn("verdict:cannot_compare", story)
                self.assertNotIn("improving", story)
                self.assertNotIn("confirmed", story)

    def test_old_measurements_of_known_costs_are_left_alone(self):
        fid = self.store_old_measurement([1.0] * 10, [0.25] * 10)
        fix = fix_tracker.fix_with_latest(self.conn, fid)
        self.assertEqual((fix["status"], fix["latest"]["verdict"]),
                         ("confirmed", "improving"))
        self.assertIn("$1.00 → $0.25 (-75%)", self.cli("fixes"))
        self.assertIn("Monthly savings: ~$", fix_tracker.build_share_card(
            db.get_fix(self.conn, fid),
            db.get_latest_fix_measurement(self.conn, fid)))

    def store_old_measurement(self, before, after):
        self.conn.execute("DELETE FROM fixes")
        fid = self.make_fix(before, after)
        baseline = json.loads(db.get_fix(self.conn, fid)["baseline_json"])
        metrics = fix_tracker.capture_baseline(
            self.conn, PROJECT, since_override=self.now - self.FIX_AGE)
        for snap in (baseline, metrics):
            snap.pop("unpriced_rows", None)

        def change(key):
            b, a = baseline[key], metrics[key]
            return {"before": b, "after": a,
                    "pct_change": fix_tracker._pct_change(b, a)}
        delta = {"plan_type": "api", "days_elapsed": 9,
                 "cost_usd": change("cost_usd"),
                 "avg_cost_per_session": change("avg_cost_per_session"),
                 "waste_events": {"before": 0, "after": 0, "pct_change": 0},
                 "api_equivalent_savings_monthly": 10.0}
        db.insert_fix_measurement(self.conn, fid, metrics, delta, "improving")
        self.conn.execute("UPDATE fixes SET status='confirmed', baseline_json=? "
                          "WHERE id=?", (json.dumps(baseline), fid))
        self.conn.commit()
        return fid

    def test_scoreboard_says_cannot_compare(self):
        fid = self.make_fix([1.0] * 10, [None] * 10)
        fix_tracker.measure_fix(self.conn, fid)
        out = io.StringIO()
        with redirect_stdout(out):
            fix_scoreboard.run_fix_scoreboard()
        self.assertIn("cannot compare", out.getvalue())
        self.assertIn("Improving: 0", out.getvalue())
        self.assertNotIn("monthly savings", out.getvalue())


# ── 2. loop spending limit ───────────────────────────────────────────────────

class LoopBudget(DisposableDB):

    def drive(self, attempt, before_run=(), **kw):
        for cost in before_run:
            self.add(cost, 10)
        args = dict(max_iterations=5, max_tokens=10**9, max_usd=1.0,
                    stall_patience=99, done_checks={},
                    rule_table={"A14": loop_driver.Rule(
                        "A14", "GATE", resolves_by="loop-iteration")},
                    budget_probe=loop_driver.make_telemetry_probe(
                        self.now - DAY, lambda: sqlite3.connect(self.path)))
        args.update(kw)
        return loop_driver.LoopDriver(**args).run(attempt)

    def spend(self, cost, green=False, axes=3):
        def fn(_i, _f):
            self.add(cost, 5)
            return loop_driver.AttemptResult(
                axes, 6, green, None if green else "A14")
        return fn

    def test_probe_reports_unknown_not_zero(self):
        for name, costs in (("all unknown", [None, None]),
                            ("one unknown", [0.25, None])):
            with self.subTest(name):
                self.clear()
                for c in costs:
                    self.add(c, 10)
                tok, usd = loop_driver.telemetry_budget_probe(
                    self.now - DAY, lambda: sqlite3.connect(self.path))
                self.assertEqual(tok, 3000)
                self.assertIsNone(usd)

    def test_unknown_spend_stops_the_loop(self):
        res = self.drive(self.spend(None))
        self.assertEqual(res["stopped_by"], "usd-unknown")
        self.assertEqual(res["outer_iterations_used"], 1)
        self.assertFalse(res["done"])
        self.assertIsNone(res["budget"]["usd_used"])
        self.assertEqual(res["budget"]["tokens_used"], 1500)

    def test_unknown_spend_before_the_first_attempt_stops_it(self):
        res = self.drive(self.spend(0.1), before_run=[None])
        self.assertEqual(res["stopped_by"], "usd-unknown")
        self.assertEqual(res["outer_iterations_used"], 0)

    def test_every_other_exit_reports_the_spend_as_unknown(self):
        exits = {
            "done": (self.spend(None, green=True), {}),
            "cap-iterations": (self.spend(None), {"max_iterations": 1}),
            # -1 never beats the driver's starting mark, so attempt 1 stalls.
            "stall": (self.spend(None, axes=-1), {"stall_patience": 1}),
            "gate-human": (self.spend(None), {"rule_table": {}}),
        }
        for stopped_by, (fn, kw) in exits.items():
            with self.subTest(stopped_by):
                self.clear()
                res = self.drive(fn, **kw)
                self.assertEqual(res["stopped_by"], stopped_by)
                self.assertIsNone(res["budget"]["usd_used"])

    def test_known_spend_still_stops_at_the_limit(self):
        res = self.drive(self.spend(0.6))
        self.assertEqual(res["stopped_by"], "cap-usd")
        self.assertEqual(res["outer_iterations_used"], 2)
        self.assertAlmostEqual(res["budget"]["usd_used"], 1.2)


# ── 3. crashes ───────────────────────────────────────────────────────────────

class Realstory(DisposableDB):

    def story(self):
        return self.cli("realstory", "--project", PROJECT)

    def waste(self, session, cost):
        self.conn.execute(
            "INSERT INTO waste_events (session_id, project, account, "
            "pattern_type, severity, turn_count, token_cost, detected_at, "
            "detail_json) VALUES (?,?,'acct','floundering','red',1,?,?,'{}')",
            (session, PROJECT, cost, self.now - 60))
        self.conn.commit()

    def test_every_row_unpriced(self):
        self.add(None, DAY, session="a", n=3)
        self.waste("a", 0.0)  # waste_patterns stores 0 for an unpriced session
        out = self.story()
        self.assertIn("Total API-equiv:   unknown", out)
        self.assertIn("Avg per session:   unknown", out)
        self.assertIn("Max single session: unknown", out)
        self.assertIn("3 of 3 request(s)", out)
        self.assertNotIn("$0.00", out)

    def test_partly_unpriced_is_marked_partial(self):
        self.add(None, DAY, session="a", n=2)
        self.add(1.5, DAY, session="b", n=2)
        out = self.story()
        self.assertIn("Total API-equiv:   $3.00?", out)
        self.assertIn("2 of 4 request(s)", out)

    def test_max_session_is_marked_when_another_session_is_unknown(self):
        self.add(None, DAY, session="a", n=5)
        self.add(0.5, DAY, session="b")
        self.assertIn("Max single session: $0.50? on ", self.story())

    def test_fully_priced_output_has_no_unknown_marks(self):
        self.add(1.5, DAY, session="b", n=2)
        self.waste("b", 0.5)
        out = self.story()
        self.assertIn("Total API-equiv:   $3.00\n", out)
        self.assertIn("Max single session: $3.00 on ", out)
        self.assertIn("1 events  $0.50\n", out)
        self.assertNotIn("unknown", out)
        self.assertNotIn("?", out)


class StoryCards(DisposableDB):

    def cards(self):
        # The sub-agent card's HAVING binds to the sessions.subagent_count
        # column, which nothing fills in, so the card cannot appear on real
        # data. Fill it in here to reach the text under test.
        self.conn.execute("UPDATE sessions SET subagent_count=9 "
                          "WHERE is_subagent=1")
        self.conn.commit()
        return {c["type"]: c for c in db.get_real_story_insights()}

    def test_every_row_unpriced(self):
        self.add(None, DAY, n=8, sub=1, parent="p")
        for d in range(2, 6):
            self.add(None, d * DAY)
        cards = self.cards()
        self.assertIn("cost unknown", cards["subagent_spike"]["finding"])
        self.assertNotIn("$", cards["subagent_spike"]["finding"])
        self.assertNotIn("cost_spike_day", cards)

    def test_partly_unpriced_subagents_are_a_lower_bound(self):
        self.add(None, DAY, n=4, sub=1, parent="p")
        self.add(1.0, DAY, n=4, sub=1, parent="p")
        self.assertIn("at least $4.00",
                      self.cards()["subagent_spike"]["finding"])

    def test_a_day_with_unknown_cost_is_left_out_of_the_spike(self):
        for d in range(2, 8):
            self.add(1.0, d * DAY)
        self.add(50.0, 9 * DAY)
        self.add(None, 10 * DAY)
        finding = self.cards()["cost_spike_day"]["finding"]
        self.assertIn("$50.00", finding)
        self.assertIn("1 day(s) left out: cost unknown", finding)

    def test_known_costs_read_as_before(self):
        self.add(1.0, DAY, n=8, sub=1, parent="p")
        for d in range(2, 8):
            self.add(1.0, d * DAY)
        self.add(90.0, 9 * DAY)
        cards = self.cards()
        self.assertIn("costing $8.00 API equivalent",
                      cards["subagent_spike"]["finding"])
        self.assertNotIn("unknown", cards["cost_spike_day"]["finding"])


class SubagentAudit(DisposableDB):

    def audit(self):
        out = io.StringIO()
        with redirect_stdout(out):
            subagent_audit.run_subagent_audit(30)
        return out.getvalue()

    def test_every_row_unpriced(self):
        self.add(None, DAY, n=5, sub=1, parent="parent-unknown")
        self.add(None, DAY, n=2)
        out = self.audit()
        self.assertNotIn("No cost data", out)
        self.assertIn("7 of 7 request(s)", out)
        self.assertIn("cost=unknown", out)
        self.assertNotIn("$0.00", out)
        self.assertNotIn("looks proportional", out)

    def test_unpriced_chain_beside_priced_work(self):
        # The crash at subagent_audit.py:125: some known cost, one unknown chain.
        self.add(None, DAY, n=5, sub=1, parent="parent-unknown")
        self.add(1.0, DAY, n=2)
        out = self.audit()
        self.assertIn("cost=unknown", out)
        self.assertIn("Main agent:  $2.0000  (2 sessions)", out)
        self.assertIn("Subagents:   unknown  (5 sessions)", out)
        self.assertNotIn("looks proportional", out)

    def test_known_costs_read_as_before(self):
        self.add(1.0, DAY, n=5, sub=1, parent="parent-known")
        self.add(1.0, DAY, n=5)
        out = self.audit()
        self.assertIn("Subagents:   $5.0000  (5 sessions) — 50.0% of total", out)
        self.assertIn("Subagent cost: $5.0000  (50% of project total)", out)
        self.assertIn("cost=$5.0000", out)
        self.assertNotIn("unknown", out)

    def test_empty_database_still_says_no_cost_data(self):
        self.assertIn("No cost data", self.audit())


if __name__ == "__main__":
    unittest.main()

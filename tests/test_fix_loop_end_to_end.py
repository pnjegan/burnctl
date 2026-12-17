"""The fix loop, run end to end as a user runs it (packet F4A).

Evidence: docs/audits/F4-EVIDENCE-FROM-F1.md. Every test runs the SHIPPED file
set from a temp HOME, with $BURNCTL_DB naming a disposable database, and from a
working directory that is neither the package nor the database's -- the layout
in which each of these defects showed.
"""
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.test_fresh_env_commands import _build_shipped_tree, _env  # noqa: E402

PROJECT = "demoproj"


def _sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class _Sandbox(unittest.TestCase):

    def setUp(self):
        self.tree, self.home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, self.tree, True)
        self.work = os.path.join(self.home, "work")
        self.dbdir = os.path.join(self.home, "elsewhere")
        os.makedirs(self.work)
        os.makedirs(self.dbdir)
        self.db = os.path.join(self.dbdir, "disposable.db")
        self.env = dict(_env(self.home), BURNCTL_DB=self.db)

    def run_cli(self, *args, stdin=""):
        return subprocess.run(
            [sys.executable, os.path.join(self.tree, "cli.py"), *args],
            cwd=self.work, env=self.env, input=stdin,
            capture_output=True, text=True, timeout=120)

    def assertClean(self, r, code=0):
        out = r.stdout + r.stderr
        self.assertNotIn("Traceback", out)
        self.assertEqual(r.returncode, code, out)

    def create_db(self):
        subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                       cwd=self.tree, env=self.env, check=True,
                       capture_output=True, timeout=60)

    def sql(self, statement, params=()):
        conn = sqlite3.connect(self.db)
        try:
            rows = conn.execute(statement, params).fetchall()
            conn.commit()
            return rows
        finally:
            conn.close()

    def add_sessions(self, n, tokens, ts):
        for i in range(n):
            self.sql(
                "INSERT INTO sessions (session_id, timestamp, project, account,"
                " model, input_tokens, output_tokens, cost_usd)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (f"s-{ts}-{i}", ts + i, PROJECT, "personal_max",
                 "claude-sonnet-5-5", tokens, 0, 0.5))

    def assertNothingCreated(self):
        self.assertEqual(os.listdir(self.dbdir), [])
        self.assertFalse(
            os.path.exists(os.path.join(self.home, ".burnctl", "data")))


class TestFixStartAndResult(_Sandbox):

    def test_start_help_renders(self):
        # --help formats every help string on any Python, so this catches a
        # stray '%' even where add_argument does not validate (before 3.15).
        r = self.run_cli("fix", "start", "--help")
        self.assertClean(r)
        self.assertIn("%X%", r.stdout)

    def test_measurement_lands_in_the_named_database(self):
        self.create_db()
        self.add_sessions(3, 1000, int(time.time()) - 86400)
        # A decoy where the old cwd-relative default looked.
        os.makedirs(os.path.join(self.work, "data"))
        decoy = os.path.join(self.work, "data", "usage.db")
        shutil.copy2(self.db, decoy)
        before = _sha(decoy)

        r = self.run_cli("fix", "start", "demo desc", "--project", PROJECT)
        self.assertClean(r)
        self.assertIn("1,000 tokens/session avg (3 sessions)", r.stdout)
        self.assertEqual(
            self.sql("SELECT fix_description, project, status"
                     " FROM burnctl_fix_measurements"),
            [("demo desc", PROJECT, "measuring")])
        self.assertEqual(_sha(decoy), before)

    def test_result_reports_a_measured_change(self):
        self.create_db()
        now = int(time.time())
        self.add_sessions(3, 1000, now - 86400)
        self.assertClean(
            self.run_cli("fix", "start", "demo desc", "--project", PROJECT))

        r = self.run_cli("fix", "result", "1")
        self.assertClean(r)
        self.assertIn("Need 10 more sessions", r.stdout)

        self.add_sessions(10, 500, now + 60)
        r = self.run_cli("fix", "result", "1")
        self.assertClean(r)
        self.assertIn("Improved: 50.0% token reduction", r.stdout)

    def test_absent_database_is_reported_and_not_created(self):
        for args in (("fix", "start", "d", "--project", PROJECT),
                     ("fix", "result", "1")):
            with self.subTest(args=args):
                r = self.run_cli(*args)
                self.assertClean(r)
                self.assertIn("No burnctl database found", r.stdout)
                self.assertNothingCreated()

    def test_a_database_that_is_not_burnctls_is_refused_unmodified(self):
        open(self.db, "w").close()
        for args in (("fix", "start", "d", "--project", PROJECT),
                     ("fix", "result", "1")):
            with self.subTest(args=args):
                r = self.run_cli(*args)
                self.assertClean(r, code=1)
                self.assertIn(self.db, r.stderr)
                self.assertEqual(os.path.getsize(self.db), 0)


class TestWasteNeverCreatesADatabase(_Sandbox):

    def test_absent_database(self):
        r = self.run_cli("waste")
        self.assertClean(r)
        self.assertIn("No burnctl data yet", r.stdout)
        self.assertNothingCreated()

    def test_empty_file_is_refused_unmodified(self):
        open(self.db, "w").close()
        r = self.run_cli("waste")
        self.assertClean(r, code=1)
        self.assertEqual(os.path.getsize(self.db), 0)

    def test_existing_database_from_an_older_version_still_works(self):
        # init_db() is also the schema upgrade. Dropping the call instead of
        # guarding it would traceback for a user who upgrades and runs `waste`
        # before `scan`.
        self.create_db()
        self.sql("DROP TABLE waste_events")
        r = self.run_cli("waste")
        self.assertClean(r)
        self.assertIn("Waste patterns detected", r.stdout)


class TestSixCommandLoop(_Sandbox):

    def test_every_step_exits_zero(self):
        self.create_db()
        now = int(time.time())
        self.add_sessions(12, 1000, now - 86400)
        self.sql("INSERT INTO waste_events (session_id, project, account,"
                 " pattern_type, severity, turn_count, token_cost, detected_at)"
                 " VALUES ('s1', ?, 'personal_max', 'repeated_reads', 'amber',"
                 " 5, 1.5, ?)", (PROJECT, now - 3600))
        self.sql("INSERT INTO fixes (created_at, project, waste_pattern, title,"
                 " fix_type, fix_detail, baseline_json, status) VALUES (?, ?,"
                 " 'repeated_reads', 'Read once', 'claude_md_rule',"
                 " 'Read each file once per session.', '{}', 'proposed')",
                 (now - 3600, PROJECT))
        claude_md = os.path.join(self.work, "CLAUDE.md")
        with open(claude_md, "w") as fh:
            fh.write("# Demo\n")

        self.assertClean(self.run_cli("fix-rules"))
        self.assertClean(self.run_cli("fix", "apply", "1", stdin="y\n"))
        with open(claude_md) as fh:
            self.assertIn("Read each file once per session.", fh.read())
        self.assertEqual(self.sql("SELECT status FROM fixes"), [("measuring",)])
        self.assertClean(
            self.run_cli("fix", "start", "demo", "--project", PROJECT))
        self.assertClean(self.run_cli("fix", "result", "1"))
        r = self.run_cli("measure", "--auto")
        self.assertClean(r)
        self.assertIn("Auto-measured 1 fix(es)", r.stdout)
        self.assertIn(" 0 errors", r.stdout)
        self.assertClean(self.run_cli("fix-scoreboard"))


if __name__ == "__main__":
    unittest.main()

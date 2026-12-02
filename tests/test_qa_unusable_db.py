"""`burnctl qa` reports an unreadable database instead of hanging.

Two earlier checks of this command against a garbage DB ended the same way:
timed out, no exit code, nothing verified. The reason is in the command, not
the checks -- daily_qa.run_all_tests() runs ~20 `npx burnctl@latest <cmd>`
subprocesses (NPX_TIMEOUT 90s each) and then curls the live dashboard, so a
bounded run cannot reach a verdict, and a check that "passes" by timing out
asserts nothing at all.

A QA report computed off a database that cannot be opened is worthless, so the
database is now validated before any of that work starts. That makes this
assertable in under a second:

  - `burnctl qa` reports it through cli.main()'s one shared handler (exit 1,
    like every other command).
  - `python3 daily_qa.py`, the cron entry point, reports the same line with
    exit 2 -- its own documented code for "STOP, do not publish", which an
    unreadable database certainly is.

Each test asserts the process FINISHED and finished FAST, so neither can pass
by hitting its bound. The healthy and absent-DB paths are deliberately not
exercised here: those runs really do take minutes and hit the network.
"""
import os
import shutil
import subprocess
import sys
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.test_fresh_env_commands import _build_shipped_tree, _env  # noqa: E402

# Comfortably above a fail-fast exit, far below the ~20 x 90s an npx sweep
# would need. Breaching this is a failure, not a pass.
FAST = 20


class QaUnusableDb(unittest.TestCase):

    def _sandbox(self):
        tmp, home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        with open(os.path.join(tmp, "data", "usage.db"), "wb") as fh:
            fh.write(b"garbage, not a sqlite database")
        return tmp, home, _env(home)

    def _run(self, argv):
        tmp, home, env = self._sandbox()
        t0 = time.monotonic()
        with open(os.devnull, "rb") as dn:
            p = subprocess.run([sys.executable, *argv], cwd=tmp, env=env,
                               stdin=dn, capture_output=True, text=True,
                               timeout=120)
        return p, time.monotonic() - t0

    def _assert_shared_report(self, p, elapsed, expected_code):
        out = p.stdout + p.stderr
        self.assertEqual(p.returncode, expected_code, out)
        self.assertIn("cannot open database at", out.lower(), out)
        self.assertNotIn("Traceback (most recent call last)", out)
        # Proof it failed fast rather than being cut off: no npx sweep began.
        self.assertNotIn("running", out.lower().split("cannot open")[0])
        self.assertLess(elapsed, FAST,
                        f"took {elapsed:.1f}s — it did not fail fast")

    def test_cli_qa_reports_it(self):
        p, elapsed = self._run(["cli.py", "qa"])
        self._assert_shared_report(p, elapsed, 1)

    def test_cron_entry_point_reports_it(self):
        p, elapsed = self._run(["daily_qa.py"])
        self._assert_shared_report(p, elapsed, 2)

    def test_trend_view_still_works_without_opening_the_db(self):
        # `--trend` only reads past reports, so it must not be blocked by an
        # unreadable DB.
        tmp, home, env = self._sandbox()
        with open(os.devnull, "rb") as dn:
            p = subprocess.run([sys.executable, "daily_qa.py", "--trend"],
                               cwd=tmp, env=env, stdin=dn, capture_output=True,
                               text=True, timeout=60)
        self.assertNotIn("Traceback (most recent call last)", p.stdout + p.stderr)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)


if __name__ == "__main__":
    unittest.main()

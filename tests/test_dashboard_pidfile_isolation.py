"""The test sandbox does not share the dashboard's pid lock with the machine.

The independent verifier of a4f8b68..a04fcf7 could not check `dashboard`
against an unreadable database: the lock file lives at /tmp/burnctl.pid,
outside the sandbox tree, so the LIVE daemon's pidfile made the sandboxed
dashboard exit "burnctl already running" before it ever reached the DB.

BURNCTL_PIDFILE overrides the location and defaults to today's path, so a
running daemon, deploy.sh and pm2 are unaffected, while the harness can point
each sandbox at its own file.

Reading cmd_dashboard for this fix turned up a second reason its unusable-DB
path was never seen: _run_dashboard is wrapped in a 5-attempt restart loop
that catches Exception, so an unusable DB would be retried five times with
exponential backoff and then exit 0 with "crashed 5 times", never printing the
shared message. An unusable DB is not transient; retrying cannot fix it.

Nothing here touches the live pidfile, and the last test asserts that.
"""
import os
import shutil
import subprocess
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.test_fresh_env_commands import _build_shipped_tree, _env  # noqa: E402

LIVE_PIDFILE = "/tmp/burnctl.pid"


def _live_state():
    if not os.path.exists(LIVE_PIDFILE):
        return None
    st = os.stat(LIVE_PIDFILE)
    return (st.st_mtime_ns, st.st_size, open(LIVE_PIDFILE, "rb").read())


class DashboardPidfileIsolation(unittest.TestCase):

    def setUp(self):
        self.live_before = _live_state()

    def tearDown(self):
        self.assertEqual(self.live_before, _live_state(),
                         "a test touched the live pidfile")

    def _sandbox(self, garbage=False):
        tmp, home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = _env(home)
        env["BURNCTL_PIDFILE"] = os.path.join(tmp, "burnctl.pid")
        if garbage:
            os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
            with open(os.path.join(tmp, "data", "usage.db"), "wb") as fh:
                fh.write(b"garbage, not a sqlite database")
        return tmp, home, env

    def test_pidfile_defaults_to_todays_path(self):
        tmp, home, env = self._sandbox()
        env.pop("BURNCTL_PIDFILE", None)
        p = subprocess.run([sys.executable, "-c",
                            "import cli; print(cli._PIDFILE)"],
                           cwd=tmp, env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.stdout.strip(), LIVE_PIDFILE, p.stderr)

    def test_pidfile_honours_the_override(self):
        tmp, home, env = self._sandbox()
        p = subprocess.run([sys.executable, "-c",
                            "import cli; print(cli._PIDFILE)"],
                           cwd=tmp, env=env, capture_output=True, text=True,
                           timeout=60)
        self.assertEqual(p.stdout.strip(), env["BURNCTL_PIDFILE"], p.stderr)

    def test_dashboard_reports_an_unreadable_db(self):
        # Bounded generously, and the assertions require a FINISHED process:
        # nothing here passes by timing out.
        tmp, home, env = self._sandbox(garbage=True)
        with open(os.devnull, "rb") as dn:
            p = subprocess.run([sys.executable, "cli.py", "dashboard",
                                "--no-browser"], cwd=tmp, env=env, stdin=dn,
                               capture_output=True, text=True, timeout=90)
        out = p.stdout + p.stderr
        self.assertNotIn("already running", out, out)
        self.assertNotIn("Traceback (most recent call last)", out)
        self.assertNotIn("crashed", out, "an unusable DB must not be retried")
        self.assertNotEqual(p.returncode, 0, out)
        self.assertIn("cannot open database at", out.lower(), out)

    def test_sandbox_dashboard_writes_only_the_sandbox_pidfile(self):
        tmp, home, env = self._sandbox(garbage=True)
        with open(os.devnull, "rb") as dn:
            subprocess.run([sys.executable, "cli.py", "dashboard",
                            "--no-browser"], cwd=tmp, env=env, stdin=dn,
                           capture_output=True, text=True, timeout=90)
        # The live file is checked in tearDown; here, assert the sandbox one
        # was not left behind either (the DB is validated before the lock).
        self.assertFalse(os.path.exists(env["BURNCTL_PIDFILE"]),
                         "a failed start left a stale sandbox pidfile")


if __name__ == "__main__":
    unittest.main()

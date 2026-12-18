"""Starting the dashboard: whose processes it stops, and the first run (F4B).

* Startup used to SIGKILL every process matching `mcp_server.py`, including
  those serving other Claude Code sessions and other projects.
* On a first run the setup wizard called cmd_dashboard() from inside a
  dashboard that already held the single-instance lock, so it refused itself
  with "already running (pid <itself>)".

SAFETY: `pgrep` is a stub that only ever names the decoy started here, so this
suite cannot reach a real process even against code that still kills.
"""
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import unittest
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.test_fresh_env_commands import _build_shipped_tree, _env  # noqa: E402


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class TestDashboardStart(unittest.TestCase):

    def setUp(self):
        self.tree, self.home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, self.tree, True)
        self.env = dict(_env(self.home),
                        BURNCTL_DB=os.path.join(self.home, "disposable.db"),
                        PYTHONUNBUFFERED="1")
        self.pidfile = self.env["BURNCTL_PIDFILE"]
        self.log = os.path.join(self.home, "out.log")
        self.stub_pgrep("exit 1")

    def stub_pgrep(self, body):
        stubs = os.path.join(self.home, "stubs")
        os.makedirs(stubs, exist_ok=True)
        path = os.path.join(stubs, "pgrep")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, 0o755)
        if not self.env["PATH"].startswith(stubs):
            self.env["PATH"] = stubs + os.pathsep + self.env["PATH"]

    def stop(self, proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(15)

    def start(self, *args, answers=""):
        """Start cli.py and return (process, port, output) once it has served
        a request; fail if it exits first."""
        port = _free_port()
        with open(self.log, "w") as out:
            proc = subprocess.Popen(
                [sys.executable, "cli.py", *args, "--no-browser",
                 "--port", str(port)],
                cwd=self.tree, env=self.env, stdin=subprocess.PIPE,
                stdout=out, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, proc)
        proc.stdin.write(answers)
        proc.stdin.close()
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self.fail(f"exited {proc.returncode} before serving:\n{self.output()}")
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/api/health", timeout=5) as r:
                    self.assertEqual(r.status, 200)
                    return proc, port, self.output()
            except OSError:
                time.sleep(0.2)
        self.fail("never served:\n" + self.output())

    def output(self):
        with open(self.log) as fh:
            return fh.read()

    def test_leaves_other_mcp_servers_running(self):
        script = os.path.join(self.home, "mcp_server.py")
        with open(script, "w") as fh:
            fh.write("import time\ntime.sleep(120)\n")
        decoy = subprocess.Popen([sys.executable, script])
        self.addCleanup(self.stop, decoy)
        self.stub_pgrep(f"echo {decoy.pid}")
        self.start("dashboard", "--skip-init")
        time.sleep(0.5)
        self.assertIsNone(decoy.poll(), "dashboard start killed a process it "
                                        "did not start")

    def assertServesAfterOneWizard(self, command):
        proc, _, out = self.start(command, answers="2\nWork\n")
        self.assertNotIn("already running", out)
        self.assertEqual(out.count("burnctl Setup"), 1, out)
        self.assertIn("Account: Work (Pro)", out)
        # The lock is still this process's, and is released on the way out.
        with open(self.pidfile) as fh:
            self.assertEqual(fh.read(), str(proc.pid))
        proc.send_signal(signal.SIGTERM)
        proc.wait(15)
        self.assertFalse(os.path.exists(self.pidfile))

    def test_first_run_goes_from_wizard_to_serving(self):
        self.assertServesAfterOneWizard("dashboard")

    def test_init_goes_from_wizard_to_serving(self):
        # Not locked when the wizard runs, but with no sessions yet the
        # dashboard it starts would ask the same questions again.
        self.assertServesAfterOneWizard("init")

    def test_a_failed_start_after_the_wizard_keeps_the_answers(self):
        # Another program takes the port while the user is answering. The
        # restart loop must retry serving, not ask again: with stdin at EOF a
        # second wizard would save its defaults over the user's plan.
        port = _free_port()
        with open(self.log, "w") as out:
            proc = subprocess.Popen(
                [sys.executable, "cli.py", "dashboard", "--no-browser",
                 "--port", str(port)],
                cwd=self.tree, env=self.env, stdin=subprocess.PIPE,
                stdout=out, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, proc)
        self.wait_for("Enter 1-4:")
        with socket.socket() as squatter:
            squatter.bind(("127.0.0.1", port))
            squatter.listen()
            proc.stdin.write("2\nWork\n")
            proc.stdin.close()
            self.wait_for("crashed (attempt 1/")
        self.wait_for(f"Dashboard: http://127.0.0.1:{port}")
        self.assertEqual(self.output().count("burnctl Setup"), 1, self.output())
        conn = sqlite3.connect(self.env["BURNCTL_DB"])
        self.addCleanup(conn.close)
        self.assertEqual(conn.execute("SELECT label, plan FROM accounts").fetchall(),
                         [("Work (Pro)", "pro")])

    def plant_transcript(self):
        # One scanned session, so "no sessions yet" is not what asks again.
        proj = os.path.join(self.home, ".claude", "projects", "demo")
        os.makedirs(proj)
        sid = "11111111-2222-3333-4444-555555555555"
        with open(os.path.join(proj, sid + ".jsonl"), "w") as fh:
            for i in range(3):
                fh.write(json.dumps({
                    "type": "assistant", "sessionId": sid, "uuid": f"u{i}",
                    "requestId": f"req_{i}",
                    "timestamp": f"2026-12-01T00:00:0{i}.000Z",
                    "message": {
                        "id": f"msg_{i}", "role": "assistant",
                        "model": "claude-opus-4-20250514",
                        "usage": {"input_tokens": 10, "output_tokens": 100},
                        "content": [{"type": "text", "text": "hi"}]}}) + "\n")

    def accounts(self):
        conn = sqlite3.connect(self.env["BURNCTL_DB"])
        self.addCleanup(conn.close)
        return conn.execute("SELECT label, plan FROM accounts").fetchall()

    def assertSecondStartDoesNotAsk(self, answers, saved):
        proc, _, out = self.start("dashboard", answers=answers)
        self.assertEqual(out.count("burnctl Setup"), 1, out)
        self.assertEqual(self.accounts(), saved)
        proc.send_signal(signal.SIGTERM)
        proc.wait(15)
        # stdin at EOF: a wizard that ran again would take every default.
        _, _, out = self.start("dashboard")
        self.assertNotIn("burnctl Setup", out)
        self.assertEqual(self.accounts(), saved)

    def test_accepting_the_default_name_is_asked_once(self):
        # Enter, Enter saves "Personal (Max)" -- the same label the unanswered
        # default account carries, so the label cannot say the wizard is done.
        self.plant_transcript()
        self.assertSecondStartDoesNotAsk("\n\n", [("Personal (Max)", "max")])

    def test_answers_given_before_any_session_are_asked_once(self):
        # No sessions yet is not "never set up": the second wizard used to
        # save its defaults over the plan the user had chosen.
        self.assertSecondStartDoesNotAsk("2\nWork\n", [("Work (Pro)", "pro")])

    def wait_for(self, text, seconds=40):
        deadline = time.monotonic() + seconds
        while text not in self.output():
            if time.monotonic() > deadline:
                self.fail(f"never printed {text!r}:\n{self.output()}")
            time.sleep(0.1)

    def test_a_second_dashboard_is_still_refused(self):
        first, _, _ = self.start("dashboard", "--skip-init")
        r = subprocess.run(
            [sys.executable, "cli.py", "dashboard", "--no-browser",
             "--skip-init", "--port", str(_free_port())],
            cwd=self.tree, env=self.env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(f"already running (pid {first.pid})", r.stderr)
        self.assertIsNone(first.poll())


if __name__ == "__main__":
    unittest.main()

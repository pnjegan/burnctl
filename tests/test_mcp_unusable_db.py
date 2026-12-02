"""`burnctl mcp` fails when the database it smoke-tests cannot be read.

The independent verifier of a4f8b68..a04fcf7 found mcp printing the shared
"cannot open database at ..." line while still exiting 0 -- the one DB-backed
command whose exit status did not report the failure.

Reading the code showed a second half to it: cmd_mcp spawns
`python3 mcp_server.py test`, whose run_test() calls init_db() with no guard,
so the CHILD tracebacked. The parent captured that traceback and reprinted it
on its own stdout, which is why the harness -- looking for a traceback on
stderr -- never saw one.

Both halves are asserted here: the parent validates the DB before it spawns
anything, and mcp_server.py's own entry point (the one Claude Code runs as an
MCP server) renders the same one-line message instead of a traceback.

Every bound below is generous and the assertions require the process to have
FINISHED; no test here passes by timing out.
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

GARBAGE = b"garbage, not a sqlite database"


def _run(args, tmp, home, timeout=120):
    with open(os.devnull, "rb") as dn:
        p = subprocess.run([sys.executable, *args], cwd=tmp, env=_env(home),
                           stdin=dn, capture_output=True, text=True,
                           timeout=timeout)
    return p.returncode, p.stdout + p.stderr


class McpUnusableDb(unittest.TestCase):

    def _sandbox(self, db=None):
        tmp, home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        if db == "garbage":
            os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
            with open(os.path.join(tmp, "data", "usage.db"), "wb") as fh:
                fh.write(GARBAGE)
        elif db == "healthy":
            subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                           cwd=tmp, env=_env(home), capture_output=True,
                           timeout=60, check=True)
        return tmp, home

    def test_mcp_exits_non_zero_on_unreadable_db(self):
        tmp, home = self._sandbox("garbage")
        rc, out = _run(["cli.py", "mcp"], tmp, home)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("cannot open database at", out.lower(), out)
        # The child's traceback must not be relayed on either stream.
        self.assertNotIn("Traceback (most recent call last)", out)

    def test_mcp_exits_zero_with_no_db(self):
        tmp, home = self._sandbox(None)
        rc, out = _run(["cli.py", "mcp"], tmp, home)
        self.assertEqual(rc, 0, out)

    def test_mcp_exits_zero_on_healthy_db(self):
        tmp, home = self._sandbox("healthy")
        rc, out = _run(["cli.py", "mcp"], tmp, home)
        self.assertEqual(rc, 0, out)

    def test_mcp_server_entry_point_reports_it_too(self):
        # `mcp_server.py test` is also run directly, and as the MCP server by
        # Claude Code. It must report the same way, not traceback.
        tmp, home = self._sandbox("garbage")
        rc, out = _run(["mcp_server.py", "test"], tmp, home)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("cannot open database at", out.lower(), out)
        self.assertNotIn("Traceback (most recent call last)", out)


if __name__ == "__main__":
    unittest.main()

"""Two statements that had drifted from the code.

Audit BURNCTL-STATE-2026-12-01:

  - section F: the backup default was moved to ~/.burnctl/backups by d5474fc,
    but README.md still told readers it "stays /root/backups/claudash" -- and
    that README ships in the npm tarball, so the shipped docs contradicted the
    shipped code on a path no non-root user can even write to.
  - section E5: scanner._parse_subagent_info's docstring claimed "~147
    sub-agent JSONL files on disk collapse to ~35 DB rows". The partial unique
    index on (session_id, request_id) means that is no longer what happens.

These tests keep both honest: the README default is compared against the
function that computes it, and the scanner docstring is held to describing the
mechanism that is actually in the schema.
"""
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import cli  # noqa: E402
import scanner  # noqa: E402
from tests.test_fresh_env_commands import (  # noqa: E402
    _build_shipped_tree, _db_path_in, _env)

README = os.path.join(REPO, "README.md")


class StaleStatements(unittest.TestCase):

    def test_readme_backup_default_matches_the_code(self):
        text = open(README).read()
        self.assertNotIn("/root/backups", text,
                         "README still documents the old maintainer-only path")
        # What the code actually defaults to, with no env override.
        for var in ("BURNCTL_BACKUP_DIR", "CLAUDASH_BACKUP_DIR"):
            saved = os.environ.pop(var, None)
            self.addCleanup(lambda v=var, s=saved: os.environ.__setitem__(v, s)
                            if s is not None else None)
        default = cli._default_backup_dir()
        self.assertEqual(default, os.path.expanduser("~/.burnctl/backups"))
        # The README must name that default, unexpanded (it is read by people
        # who are not this machine's owner).
        self.assertIn("~/.burnctl/backups", text)
        # And it must still tell upgraders how to keep an existing sync.
        self.assertIn("BURNCTL_BACKUP_DIR", text)

    def test_scanner_subagent_docstring_is_not_stale(self):
        doc = scanner._parse_subagent_info.__doc__
        for stale in ("147", "~35 DB", "collapse to"):
            self.assertNotIn(stale, doc, f"stale claim {stale!r} still in docstring")
        # It must describe the mechanism that is in the schema today.
        self.assertIn("request_id", doc)
        self.assertIn("source_path", doc)
        # Any figure it quotes carries the date it was measured.
        if re.search(r"\d{3,}", doc):
            self.assertRegex(doc, r"\d{4}-\d{2}-\d{2}",
                             "a figure without the date it was measured")

    def test_per_request_identity_is_really_in_the_schema(self):
        # The docstring's claim, checked against a freshly created DB rather
        # than against the real one: each billed request gets its own row via
        # the partial unique index, so sibling subagents under one parent
        # sessionId are no longer folded together.
        tmp, home = _build_shipped_tree()
        try:
            subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                           cwd=tmp, env=_env(home), capture_output=True,
                           timeout=60, check=True)
            conn = sqlite3.connect(_db_path_in(tmp, _env(home)))
            sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='index' "
                "AND name='idx_sessions_sid_request'").fetchone()
            conn.close()
            self.assertIsNotNone(sql, "the partial unique index is gone")
            self.assertIn("UNIQUE", sql[0])
            self.assertIn("session_id", sql[0])
            self.assertIn("request_id", sql[0])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

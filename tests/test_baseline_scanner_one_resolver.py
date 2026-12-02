"""baseline_scanner resolves the DB through the one resolver, like everything else.

The independent verifier of a8beec2..f67a010 found the last private copy of
the candidate list: `_read_tracked_projects()` still opened the first of
`["data/usage.db", "~/.burnctl/data/usage.db"]`. It never reaches a
user-facing message (it degrades to None with a stderr warning), so it could
not produce a second path spelling -- but it is a second ORDER, and its first
candidate is CWD-RELATIVE. Run `burnctl baseline` from anywhere but the repo
root and this function reads a different file from the one every other
command reads, or no file at all: the baseline would be scoped by a
tracked_projects row that the rest of burnctl cannot see.

Asserted here: it reads whatever db.resolved_db_path() names, a cwd-local
`data/usage.db` does not shadow that, and an unusable DB still degrades to
None instead of raising -- scan_baseline() must never raise on a bad source.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import baseline_scanner  # noqa: E402
import db  # noqa: E402


def _seed(path, value):
    """A minimal usage.db carrying one settings row."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT)")
    if value is not None:
        conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)",
                     ("tracked_projects", value))
    conn.commit()
    conn.close()


class BaselineScannerUsesTheOneResolver(unittest.TestCase):

    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="burnctl-baseline-resolver-")
        # Run from a directory with no DB of its own, so a module that still
        # carried the cwd-relative candidate finds nothing rather than the
        # real repo DB.
        os.chdir(self.tmp)
        self.project = os.path.join(self.tmp, "a-project")
        os.makedirs(self.project)

    def tearDown(self):
        os.chdir(self._cwd)
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_reads_the_db_the_shared_resolver_names(self):
        resolved = os.path.join(self.tmp, "elsewhere", "usage.db")
        _seed(resolved, json.dumps([self.project]))
        with mock.patch.object(db, "resolved_db_path", return_value=resolved):
            self.assertEqual(baseline_scanner._read_tracked_projects(),
                             [self.project])

    def test_a_cwd_local_db_does_not_shadow_the_resolver(self):
        decoy = os.path.join(self.tmp, "decoy")
        os.makedirs(decoy)
        _seed(os.path.join(self.tmp, "data", "usage.db"), json.dumps([decoy]))
        resolved = os.path.join(self.tmp, "elsewhere", "usage.db")
        _seed(resolved, json.dumps([self.project]))
        with mock.patch.object(db, "resolved_db_path", return_value=resolved):
            self.assertEqual(baseline_scanner._read_tracked_projects(),
                             [self.project])

    def test_no_db_at_all_is_still_None(self):
        with mock.patch.object(db, "resolved_db_path", return_value=None):
            self.assertIsNone(baseline_scanner._read_tracked_projects())

    def test_unusable_db_degrades_to_none_without_raising(self):
        garbage = os.path.join(self.tmp, "elsewhere", "usage.db")
        os.makedirs(os.path.dirname(garbage), exist_ok=True)
        with open(garbage, "w") as fh:
            fh.write("not a sqlite file at all\n")
        with mock.patch.object(db, "resolved_db_path", return_value=garbage):
            self.assertIsNone(baseline_scanner._read_tracked_projects())

    def test_it_compiles_no_candidate_list_of_its_own(self):
        # Checked on the code object, not the prose: the docstring is free to
        # record which path the old private list started with (every sibling
        # load_db() docstring does), but no DB path may be a literal the
        # function actually evaluates.
        fn = baseline_scanner._read_tracked_projects
        literals = [c for c in fn.__code__.co_consts
                    if isinstance(c, str) and c != fn.__doc__]
        for lit in literals:
            self.assertNotIn("usage.db", lit,
                             f"_read_tracked_projects compiles a DB path: {lit!r}")
        self.assertIn("resolved_db_path", fn.__code__.co_names)


if __name__ == "__main__":
    unittest.main()

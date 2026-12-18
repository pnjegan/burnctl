"""A user groups projects from ~/.burnctl/projects.json, not by editing source.

THE GAP. The only way to name a project was config.PROJECT_MAP -- a Python
file inside the installed package, overwritten by every upgrade. Anyone who
installed from npm therefore had every session tagged "Other" with no
supported way to change it.

THE CONTRACT pinned here.
  * ~/.burnctl/projects.json is a keyword -> project-name map. A keyword is a
    substring of the transcript's folder path, case-insensitive.
  * It is merged OVER the built-in map (account_projects / config.PROJECT_MAP):
    a user keyword is checked first, and the built-in entries stay.
  * `scan` and `scan --reprocess` both honour it; rows already tagged "Other"
    are regrouped by a reprocess.
  * A missing file changes nothing. An unreadable or malformed file is ignored
    with one line on stderr and never stops a scan.
  * $BURNCTL_PROJECTS names another file. The repo conftest points it at a
    path that does not exist, so a developer's real projects.json cannot
    regroup the suite's fixtures.

Isolation: the end-to-end tests run cli.py in a subprocess with HOME and
BURNCTL_DB inside the test's own temp directory, and BURNCTL_PROJECTS unset,
so the DEFAULT path is what is exercised.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import db        # noqa: E402
import scanner   # noqa: E402


def _conn(rows=()):
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE account_projects ("
        " account_id TEXT, project_name TEXT, keywords TEXT,"
        " PRIMARY KEY (account_id, project_name))")
    conn.executemany(
        "INSERT INTO account_projects (account_id, project_name, keywords) "
        "VALUES (?, ?, ?)", rows)
    conn.commit()
    return conn


class _UserFile(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="user-projmap-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = os.path.join(self.tmp, "projects.json")
        p = mock.patch.dict(os.environ, {"BURNCTL_PROJECTS": self.path})
        p.start()
        self.addCleanup(p.stop)

    def write(self, text):
        with open(self.path, "w") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))

    def resolve(self, folder, rows=()):
        conn = _conn(rows)
        try:
            return scanner.resolve_project(folder, db.get_project_map_config(conn))
        finally:
            conn.close()


class MergedOverTheBuiltInMap(_UserFile):

    def test_a_user_keyword_names_a_project(self):
        self.write({"alpha": "Alpha"})
        self.assertEqual("Alpha", self.resolve("/x/-home-u-Projects-alpha")[0])

    def test_keywords_are_case_insensitive(self):
        self.write({"ALPHA": "Alpha"})
        self.assertEqual("Alpha", self.resolve("/x/-home-u-Projects-Alpha")[0])

    def test_built_in_entries_are_kept(self):
        self.write({"alpha": "Alpha"})
        rows = [("work", "Beta", json.dumps(["beta"]))]
        self.assertEqual(("Beta", "work"), self.resolve("/x/beta-app", rows))
        self.assertEqual("Alpha", self.resolve("/x/alpha-app", rows)[0])

    def test_the_user_file_wins_over_a_built_in_keyword(self):
        self.write({"shared-tool": "Mine"})
        rows = [("work", "Theirs", json.dumps(["shared"]))]
        self.assertEqual("Mine", self.resolve("/x/shared-tool", rows)[0])

    def test_adding_a_keyword_to_a_built_in_project_keeps_its_account(self):
        self.write({"gamma": "Beta"})
        rows = [("work", "Beta", json.dumps(["beta"]))]
        self.assertEqual(("Beta", "work"), self.resolve("/x/gamma", rows))
        self.assertEqual(("Beta", "work"), self.resolve("/x/beta", rows))

    def test_an_entry_may_name_its_account(self):
        self.write({"alpha": {"name": "Alpha", "account": "work"}})
        self.assertEqual(("Alpha", "work"), self.resolve("/x/alpha"))

    def test_keys_starting_with_underscore_are_notes(self):
        self.write({"_comment": "x marks nothing", "alpha": "Alpha"})
        self.assertEqual("Other", self.resolve("/x/_comment")[0])
        self.assertEqual("Alpha", self.resolve("/x/alpha")[0])


class AFileThatCannotBeUsedChangesNothing(_UserFile):

    def baseline(self, rows):
        with mock.patch.dict(os.environ,
                             {"BURNCTL_PROJECTS": self.path + ".absent"}):
            conn = _conn(rows)
            try:
                return db.get_project_map_config(conn)
            finally:
                conn.close()

    def current(self, rows):
        conn = _conn(rows)
        try:
            return db.get_project_map_config(conn)
        finally:
            conn.close()

    def test_missing_file(self):
        rows = [("work", "Beta", json.dumps(["beta"]))]
        self.assertEqual({"Beta": {"keywords": ["beta"], "account": "work"}},
                         self.current(rows))

    def test_malformed_or_wrongly_shaped_files_are_ignored(self):
        rows = [("work", "Beta", json.dumps(["beta"]))]
        want = self.baseline(rows)
        for bad in ("{not json", "[1, 2]", '"just a string"', ""):
            with self.subTest(bad=bad):
                self.write(bad)
                self.assertEqual(want, self.current(rows))

    def test_absurdly_nested_json_is_ignored_not_raised(self):
        rows = [("work", "Beta", json.dumps(["beta"]))]
        want = self.baseline(rows)
        self.write("[" * 200000)
        self.assertEqual(want, self.current(rows))

    def test_a_byte_order_mark_is_accepted(self):
        with open(self.path, "wb") as fh:
            fh.write(b"\xef\xbb\xbf" + json.dumps({"alpha": "Alpha"}).encode())
        self.assertIn("Alpha", self.current(()))

    def test_a_skipped_entry_is_not_reported_as_the_whole_file_ignored(self):
        import contextlib
        import io
        self.write({"n-%s" % os.path.basename(self.tmp): 5, "alpha": "Alpha"})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertIn("Alpha", self.current(()))
        self.assertIn("skipping one entry in", err.getvalue())
        self.assertNotIn("ignoring", err.getvalue())

    def test_a_user_keyword_moves_a_built_in_project_to_the_front(self):
        """Documented consequence, pinned so it cannot change unnoticed."""
        rows = [("a", "First", json.dumps(["app"])),
                ("a", "Second", json.dumps(["app-two"]))]
        self.assertEqual("First", scanner.resolve_project(
            "/x/app-two", self.current(rows))[0])
        self.write({"zzz": "Second"})
        self.assertEqual("Second", scanner.resolve_project(
            "/x/app-two", self.current(rows))[0])

    def test_unusable_entries_are_skipped_and_the_rest_kept(self):
        self.write({"": "Empty", "n": 5, "o": {"account": "work"},
                    "alpha": "Alpha", "blank": "  "})
        got = self.current(())
        self.assertEqual({"Alpha": {"keywords": ["alpha"],
                                    "account": "personal_max"}}, got)


SID_A = "aaaaaaaa-0000-0000-0000-000000000001"
SID_B = "bbbbbbbb-0000-0000-0000-000000000002"
SID_C = "cccccccc-0000-0000-0000-000000000003"


def _line(sid):
    return json.dumps({
        "type": "assistant", "sessionId": sid, "requestId": "req-" + sid[:8],
        "timestamp": "2026-12-01T00:00:00.000Z",
        "message": {"id": "msg-" + sid[:8], "role": "assistant",
                    "model": "claude-opus-4-20250514",
                    "usage": {"input_tokens": 10, "output_tokens": 100},
                    "content": [{"type": "text", "text": "hi"}]},
    }) + "\n"


class _Cli(unittest.TestCase):
    """cli.py in a subprocess, default ~/.burnctl/projects.json path."""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="user-projmap-e2e-")
        os.chmod(self.work, 0o700)
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.home = os.path.join(self.work, "home")
        self.dbfile = os.path.join(self.work, "usage.db")
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": self.home,
            "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
            "BURNCTL_DB": self.dbfile,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        root = os.path.join(self.home, ".claude", "projects")
        self.files = {}
        for sid, folder in ((SID_A, "-home-u-Projects-alpha-app"),
                            (SID_B, "-home-u-Projects-beta-site"),
                            (SID_C, "-home-u-misc")):
            path = os.path.join(root, folder, sid + ".jsonl")
            os.makedirs(os.path.dirname(path))
            with open(path, "w") as fh:
                fh.write(_line(sid))
            self.files[sid] = path

    def cli(self, *args):
        r = subprocess.run([sys.executable, os.path.join(REPO, "cli.py"), *args],
                           cwd=self.work, env=self.env, capture_output=True,
                           text=True, timeout=180, stdin=subprocess.DEVNULL)
        self.assertEqual(0, r.returncode,
                         f"cli.py {args} failed:\n{r.stdout}\n{r.stderr}")
        return r.stdout + r.stderr

    def write_user_map(self, mapping):
        d = os.path.join(self.home, ".burnctl")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "projects.json"), "w") as fh:
            json.dump(mapping, fh)

    def projects(self):
        con = sqlite3.connect(f"file:{self.dbfile}?mode=ro", uri=True)
        try:
            return dict(con.execute(
                "SELECT session_id, project FROM sessions"))
        finally:
            con.close()


class EndToEnd(_Cli):

    def test_an_all_other_database_groups_after_a_reprocess(self):
        self.cli("scan")
        self.assertEqual({SID_A: "Other", SID_B: "Other", SID_C: "Other"},
                         self.projects(),
                         "fixture must start with every session tagged Other")
        self.write_user_map({"alpha": "Alpha", "beta": "Beta"})
        self.cli("scan", "--reprocess")
        self.assertEqual({SID_A: "Alpha", SID_B: "Beta", SID_C: "Other"},
                         self.projects())

    def test_a_first_scan_uses_the_file(self):
        self.write_user_map({"alpha": "Alpha", "beta": "Beta"})
        self.cli("scan")
        self.assertEqual({SID_A: "Alpha", SID_B: "Beta", SID_C: "Other"},
                         self.projects())

    def test_a_malformed_file_does_not_stop_a_scan(self):
        d = os.path.join(self.home, ".burnctl")
        os.makedirs(d)
        with open(os.path.join(d, "projects.json"), "w") as fh:
            fh.write("{not json")
        out = self.cli("scan")
        self.assertEqual({SID_A: "Other", SID_B: "Other", SID_C: "Other"},
                         self.projects())
        self.assertIn("projects.json", out,
                      "an ignored file must be named, not dropped silently")


class TheHintsPointAtTheFile(_Cli):
    """What a user is told to do must be the thing that works for them."""

    def test_show_other_names_the_json_file_not_config_py(self):
        self.cli("scan")
        out = self.cli("show-other")
        self.assertIn(os.path.join(self.home, ".burnctl", "projects.json"), out)
        self.assertIn("scan --reprocess", out)
        self.assertNotIn("config.py", out)

    def test_no_printed_line_in_cli_sends_a_user_to_config_py(self):
        with open(os.path.join(REPO, "cli.py")) as fh:
            bad = [f"cli.py:{n}: {line.strip()}"
                   for n, line in enumerate(fh, 1)
                   if "print(" in line and "config.py" in line]
        self.assertEqual([], bad)


class TheSuiteCannotSeeADevelopersFile(unittest.TestCase):

    def test_conftest_points_the_override_at_nothing(self):
        path = os.environ.get("BURNCTL_PROJECTS")
        self.assertTrue(path, "conftest.py must set BURNCTL_PROJECTS")
        self.assertFalse(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()

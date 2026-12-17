"""An installed `burnctl` acts on the directory it was run in (packet F4B).

bin/burnctl.js used to start cli.py with the package folder as its cwd, so
`fix apply` never saw the project's CLAUDE.md and edited ~/.claude/CLAUDE.md,
and `fix-rules` saved its output inside the package. These go through the real
launcher; running cli.py directly cannot show the defect.
"""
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

RULE = "Read each file once per session."
OUTFILE = "generated-claude-rules.txt"


@unittest.skipUnless(shutil.which("node"), "the launcher needs node")
class TestLauncherKeepsTheUsersDirectory(unittest.TestCase):

    def setUp(self):
        self.pkg, self.home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, self.pkg, True)
        # npm always ships package.json, so files[] does not list it.
        shutil.copy2(os.path.join(REPO, "package.json"), self.pkg)
        self.project = os.path.join(self.home, "my project")
        self.global_md = os.path.join(self.home, ".claude", "CLAUDE.md")
        os.makedirs(self.project)
        os.makedirs(os.path.dirname(self.global_md))
        with open(self.global_md, "w") as fh:
            fh.write("# global\n")
        self.db = os.path.join(self.home, "disposable.db")
        self.env = dict(_env(self.home), BURNCTL_DB=self.db)
        subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                       cwd=self.pkg, env=self.env, check=True,
                       capture_output=True, timeout=60)
        conn = sqlite3.connect(self.db)
        conn.execute(
            "INSERT INTO fixes (created_at, project, waste_pattern, title,"
            " fix_type, fix_detail, baseline_json, status) VALUES (?, 'demo',"
            " 'repeated_reads', 'Read once', 'claude_md_rule', ?, '{}',"
            " 'proposed')", (int(time.time()), RULE))
        conn.commit()
        conn.close()

    def burnctl(self, *args, stdin=""):
        r = subprocess.run(
            ["node", os.path.join(self.pkg, "bin", "burnctl.js"), *args],
            cwd=self.project, env=self.env, input=stdin,
            capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def read(self, path):
        with open(path) as fh:
            return fh.read()

    def test_fix_apply_edits_the_projects_claude_md(self):
        project_md = os.path.join(self.project, "CLAUDE.md")
        with open(project_md, "w") as fh:
            fh.write("# project\n")
        self.burnctl("fix", "apply", "1", stdin="y\n")
        self.assertIn(RULE, self.read(project_md))
        self.assertEqual(self.read(self.global_md), "# global\n")
        conn = sqlite3.connect(self.db)
        recorded = conn.execute("SELECT applied_to_path FROM fixes").fetchone()[0]
        conn.close()
        self.assertEqual(os.path.realpath(recorded), os.path.realpath(project_md))

    def test_fix_rules_saves_into_the_project(self):
        self.burnctl("fix-rules")
        self.assertTrue(os.path.exists(os.path.join(self.project, OUTFILE)))
        self.assertFalse(os.path.exists(os.path.join(self.pkg, OUTFILE)))

    def test_a_database_in_the_users_folder_is_not_adopted(self):
        # Running in the user's directory must not make a data/usage.db that
        # happens to be there look like burnctl's. A complete burnctl database
        # is the worst case: it would be read without any error.
        os.makedirs(os.path.join(self.project, "data"))
        shutil.move(self.db, os.path.join(self.project, "data", "usage.db"))
        for cmd in ("statusline", "burnrate", "block", "loops"):
            with self.subTest(cmd=cmd):
                r = subprocess.run(
                    ["node", os.path.join(self.pkg, "bin", "burnctl.js"), cmd],
                    cwd=self.project, env=self.env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True, timeout=60)
                self.assertIn("No burnctl database found", r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()

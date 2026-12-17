"""`burnctl qa` must not fail an install for being an install (packet F4A).

Two local checks reported DOD on every clean install: one imports a tool the
tarball did not carry, the other wants a folder a private cron job writes on
the maintainer's machine. These tests run both checks from the shipped file set.
"""
import json
import os
import shutil
import subprocess
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.test_fresh_env_commands import _build_shipped_tree, _env  # noqa: E402


class TestQaChecksOnACleanInstall(unittest.TestCase):

    def setUp(self):
        self.tree, self.home = _build_shipped_tree()
        self.addCleanup(shutil.rmtree, self.tree, True)

    def check(self, name, tree=None):
        r = subprocess.run(
            [sys.executable, "-c",
             f"import json, daily_qa; print(json.dumps(daily_qa.{name}()))"],
            cwd=tree or self.tree, env=_env(self.home),
            capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def plant_violation(self, tree):
        with open(os.path.join(tree, "planted.py"), "w") as fh:
            fh.write("url = 'https://claude.ai/" + "api/organizations'\n")

    def test_banned_strings_gate_runs_and_passes(self):
        status, evidence = self.check("check_banned_strings")
        self.assertEqual(status, "WOW", evidence)

    def test_banned_strings_gate_still_detects_in_an_install(self):
        self.plant_violation(self.tree)
        status, evidence = self.check("check_banned_strings")
        self.assertEqual(status, "DOD", evidence)
        self.assertIn("planted.py", evidence)

    def test_gate_scans_an_install_ignored_by_an_enclosing_repo(self):
        # `npm install` inside somebody's repo: node_modules is ignored, so
        # `git ls-files` succeeds and lists nothing. Zero files is not a pass.
        project = os.path.join(self.home, "project")
        installed = os.path.join(project, "node_modules", "burnctl")
        shutil.copytree(self.tree, installed,
                        ignore=shutil.ignore_patterns("home"))
        with open(os.path.join(project, ".gitignore"), "w") as fh:
            fh.write("node_modules/\n")
        subprocess.run(["git", "init", "-q", project], check=True,
                       env=_env(self.home), capture_output=True)
        self.plant_violation(installed)
        status, evidence = self.check("check_banned_strings", installed)
        self.assertEqual(status, "DOD", evidence)
        self.assertIn("planted.py", evidence)

    def test_missing_research_reports_does_not_fail_an_install(self):
        status, evidence = self.check("check_researcher_staleness")
        self.assertEqual(status, "OK", evidence)
        self.assertIn("not applicable", evidence)

    def test_missing_research_reports_still_fails_a_checkout(self):
        # The maintainer's pre-publish gate keeps its teeth.
        os.makedirs(os.path.join(self.tree, ".git"))
        status, evidence = self.check("check_researcher_staleness")
        self.assertEqual(status, "DOD", evidence)


if __name__ == "__main__":
    unittest.main()

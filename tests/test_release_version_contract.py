"""Release-version contract: the version string, its readers, and its notes agree.

Why this exists. `4de9515` ("Release 4.6.0") shipped the whole 4.6.0 changelog
but could not carry the version string -- the permission layer refused the
package.json write, so the commit landed with `"version": "4.5.9"` and recorded
the gap in prose for a human to close later (`CHANGELOG.md` "Not done"). Prose
does not fail a build. The release sat one manual edit short of publishable with
nothing mechanical saying so, and `burnctl --version` reported the previous
release.

Three invariants close that hole:

  1. package.json carries a plain semver. The publish surface reads it directly
     (`bin/burnctl.js:9`), so a malformed value reaches npm unexamined.

  2. `_version.VERSION` equals it. `_version.py` exists to be the single source
     for the Python side -- `cli.py`, `server.py` and `mcp_server.py` all import
     from it -- so a drift here means `burnctl --version` and the npm metadata
     disagree about what is installed.

  3. CHANGELOG.md carries a heading for that exact version. This is the one that
     would have caught 4de9515: bumping the version without notes, or writing
     notes without bumping the version, both fail. Both heading styles in the
     file are accepted (`## v4.6.0 -- ...` and
     `## [2026-05-25] Session 56 -- v4.5.8 -- ...`).

Deliberately NOT asserted: any specific version number. A test pinned to
"4.6.0" would need editing at every release and would pass for the wrong reason
once edited -- it would assert the edit, not the agreement.

Stdlib only; unittest.
"""
import json
import os
import re
import unittest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PKG = os.path.join(_REPO, "package.json")
_CHANGELOG = os.path.join(_REPO, "CHANGELOG.md")

_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")


def _pkg_version():
    with open(_PKG) as f:
        return json.load(f)["version"]


class ReleaseVersionContract(unittest.TestCase):

    def test_package_json_version_is_plain_semver(self):
        v = _pkg_version()
        self.assertRegex(
            v, _SEMVER_RE,
            f"package.json version {v!r} is not MAJOR.MINOR.PATCH")

    def test_version_module_matches_package_json(self):
        import _version
        self.assertEqual(
            _version.VERSION, _pkg_version(),
            "_version.VERSION disagrees with package.json -- `burnctl --version` "
            "would report a different release than npm installed")

    def test_changelog_has_a_heading_for_the_shipped_version(self):
        v = _pkg_version()
        with open(_CHANGELOG) as f:
            changelog = f.read()
        # A markdown heading line that names this exact version. \b-anchored so
        # 4.6.0 does not match 4.6.01, and the `v` is optional because the file
        # uses both styles.
        pattern = re.compile(
            r"^#{2,}\s+.*\bv?" + re.escape(v) + r"\b", re.MULTILINE)
        self.assertTrue(
            pattern.search(changelog),
            f"no CHANGELOG.md heading names version {v}. Either the version was "
            f"bumped without release notes, or the notes were written without "
            f"bumping package.json (the 4de9515 failure mode).")


if __name__ == "__main__":
    unittest.main()

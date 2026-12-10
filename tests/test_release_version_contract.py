"""Release-version contract: the version string, its readers, and its notes agree.

Why this exists. `4de9515` ("Release 4.6.0") shipped the whole 4.6.0 changelog
but could not carry the version string -- the permission layer refused the
package.json write, so the commit landed with `"version": "4.5.9"` and recorded
the gap in prose for a human to close later (`CHANGELOG.md` "Not done"). Prose
does not fail a build. The release sat one manual edit short of publishable with
nothing mechanical saying so, and `burnctl --version` reported the previous
release.

Three invariants, of which ONLY THE THIRD can fail on a bad version bump:

  1. package.json carries a plain semver. The publish surface reads it directly
     (`bin/burnctl.js:9`), so a malformed value reaches npm unexamined. Rejects
     a malformed hand-edit; nothing else.

  2. `_version.VERSION` equals it. Near-tautological by construction, and said
     so plainly rather than counted as a third guard: `_version.py` reads
     package.json at import, so the two can only disagree if someone rewrites
     `_version.py` to hardcode. That -- anti-hardcoding -- is its whole value.
     It CANNOT catch a bump that failed to propagate.

  3. CHANGELOG.md carries a release heading for that exact version. This is the
     one that would have caught 4de9515: bumping the version without notes, and
     writing notes without bumping the version, both fail it. Both heading
     styles in the file are accepted (`## v4.6.0 -- ...` and
     `## [2026-05-25] Session 56 -- v4.5.8 -- ...`).

Fenced code blocks are stripped before the search. Without that, any `##` line
inside a ``` fence satisfies invariant 3 -- a documented example, a quoted
heading, a roadmap line -- and the guard passes on a release with no notes at
all. This file already carries "deferred to v4.6.0" style prose at
`CHANGELOG.md:3089` and `:3112`; those are body text today, but the shape is one
edit away from being a heading.

WHAT THIS DOES NOT CATCH, stated so nobody mistakes it for a full release gate:

  - **A downgrade to a previously released version.** Setting the version to
    `4.5.8` passes, because a v4.5.8 heading exists. Nothing here requires the
    match to be the newest or topmost heading, and in this file it cannot: the
    sections are not in version order (`## [2026-05-25] ... v4.5.8` is at line 3
    while `## v4.6.0` is at line 4506), so "newest heading" has no well-defined
    meaning to assert against. An honest limit beats a guard that looks total.
  - **Whether the release is tagged or published.** Both are human actions
    outside the working tree. `git tag` and npm are deliberately not consulted:
    a test that fails until someone publishes would be red on every development
    commit.
  - **The `--version` output of the CLIs.** `cli.py` and `bin/burnctl.js` are
    verified by hand at release time, not here; asserting them would mean
    spawning two interpreters for a value this file already pins at the source.

Deliberately NOT asserted: any literal version number. A test pinned to "4.6.0"
would need editing at every release and would pass for the wrong reason once
edited -- it would assert the edit, not the agreement.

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
_FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _pkg_version():
    with open(_PKG) as f:
        return json.load(f)["version"]


def _strip_fenced_blocks(text):
    """Drop fenced code blocks, so a `##` line inside one cannot pass as a
    heading. Toggle on any ``` or ~~~ line; an unterminated fence swallows the
    rest of the file, which fails closed (the version then has no heading)."""
    out, in_fence = [], False
    for line in text.splitlines():
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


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
            "_version.VERSION disagrees with package.json -- it has been made to "
            "hardcode a version instead of reading the single source")

    def test_changelog_has_a_heading_for_the_shipped_version(self):
        v = _pkg_version()
        with open(_CHANGELOG) as f:
            changelog = _strip_fenced_blocks(f.read())
        # A markdown heading line naming this exact version. \b-anchored so
        # 4.6.0 does not match 4.6.01, and the `v` is optional because the file
        # uses both heading styles.
        pattern = re.compile(
            r"^#{2,}\s+.*\bv?" + re.escape(v) + r"\b", re.MULTILINE)
        self.assertTrue(
            pattern.search(changelog),
            f"no CHANGELOG.md heading names version {v}. Either the version was "
            f"bumped without release notes, or the notes were written without "
            f"bumping package.json (the 4de9515 failure mode).")


class StripFencedBlocks(unittest.TestCase):
    """The stripping is the load-bearing part of invariant 3, so it is tested
    directly rather than trusted."""

    def test_heading_inside_a_fence_is_not_a_heading(self):
        doc = "```\n## Someday maybe we will ship v9.9.9\n```\n"
        self.assertNotIn("9.9.9", _strip_fenced_blocks(doc))

    def test_real_heading_survives(self):
        doc = "## v4.6.0 -- real release\n\n```\ncode\n```\n"
        self.assertIn("## v4.6.0 -- real release", _strip_fenced_blocks(doc))

    def test_tilde_fences_are_stripped_too(self):
        doc = "~~~\n## v9.9.9 inside a tilde fence\n~~~\n"
        self.assertNotIn("9.9.9", _strip_fenced_blocks(doc))

    def test_unterminated_fence_fails_closed(self):
        doc = "```\n## v9.9.9 after an unclosed fence\n"
        self.assertNotIn("9.9.9", _strip_fenced_blocks(doc))


if __name__ == "__main__":
    unittest.main()

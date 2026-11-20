"""Permanent tarball hygiene guard (docs/goals/GENERICIZE-PROJECT-MAP.md, A3).

The shipped npm package must contain ZERO maintainer project names. This test is
the machine-checkable definition of done: it builds the ACTUAL tarball the way
`npm publish` would (``npm pack``), extracts it, and greps every shipped file for
every maintainer name. A future commit that reintroduces a name — in code, a
comment, a docstring, or the README — fails this suite automatically.

The name list (``MAINTAINER_NAMES``) is the single source of truth, shared with
the STATE-1 inventory. Add to it, never subtract: a name that mattered once can
be reintroduced by a careless paste later.

Scope note: "Claudash" is the tool's OWN former brand (not a separate maintainer
project) and is deliberately NOT on this list — it is governed by a separate
standing rule and is asserted by daily_qa.py's own guard. Adding it here would
make this test flag that very guard.

TWO SURFACES, and they are NOT the same. npm and git publish separately, and
which one a file reaches is decided by package.json ``files``, not by the file
being in the repo. A green tarball scan means "no maintainer names in the npm
tarball" — it has never meant "no maintainer names published". The git surface
is covered by the ratchet below (``GIT_BASELINE``), added 2026-11-20 after a
count showed 17 tracked files already carrying 179 such lines on a public
remote while this test was passing.

Two modes, never a silent pass:
  * npm present  -> pack the real tarball and scan it (the true teeth).
  * npm absent   -> scan the reconstructed package.json ``files`` allow-list
                    directly (catches the same reintroduction), and SAY SO.

Stdlib only; unittest (matches the repo's other suites).
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ── The authoritative maintainer-name list (Bucket A). Single source. ──
# Labels + the keyword fragments that identify the same projects. Each entry is
# matched case-insensitively. Entries in WORD_BOUNDED must not match as a
# substring of an innocent word (e.g. "Knowl" inside "Knowledge").
MAINTAINER_NAMES = [
    "WealthOS", "Narthex", "Digivaul", "SocialLearn", "socialmedialearn",
    "Tidify", "WikiLoop", "Brainworks", "CareerOps", "career-ops", "career_ops",
    "wealth-journal", "wealth-tracker",
    # Maintainer filesystem-layout fragments that leaked in dir-guess comments.
    "resumestiffs", "newprojects",
]
WORD_BOUNDED = ["Knowl"]

# ── The git surface: a RATCHET, not a clean-room assertion. ──
# The tarball test above asserts zero. This repository's git history cannot
# assert zero, because the names are already in it: measured 2026-11-20 with
# the pattern set above over `git ls-files`, 17 tracked files carry 179
# matching lines. The remote (github.com/pnjegan/burnctl) is public, so those
# are already published; a test that merely failed on all 179 would be red
# forever and would teach everyone to ignore it.
#
# So the baseline below freezes the known exposure and the test asserts it can
# only SHRINK. A new file, or one extra line in a listed file, fails. A file
# that drops below its number ALSO fails, asking for the baseline to be
# tightened — otherwise genericizing work silently buys back slack for the
# next careless paste.
#
# This file is excluded from its own scan: MAINTAINER_NAMES is the detector
# definition, textually identical to what it hunts by construction. Excluding
# the scanning session is not enough; the pattern list itself must be skipped.
GIT_SELF_EXCLUDE = "tests/test_tarball_no_maintainer_names.py"

GIT_BASELINE = {
    ".deferred-tds-2026-04-29.md": 1,
    "CHANGELOG.md": 79,
    "TECH_DEBT.md": 14,
    "burnctl-headroom-harness.md": 7,
    "burnctl_test_runner.py": 7,
    "docs/BUILD-STORY.md": 4,
    "docs/LOOP-GROUND-TRUTH.md": 1,
    "docs/PUBLISH-READINESS.md": 1,
    "docs/SESSION-STATE.md": 11,
    "docs/sessions/2026-04-30-handoff.md": 1,
    "docs/sessions/2026-05-08.md": 12,
    "docs/skill-relevance-design.md": 12,
    "tests/test_applied_at_backfill.py": 6,
    "tests/test_compute_delta_savings_gate.py": 6,
    "tests/test_fix_rules_savings_gate.py": 6,
    "tests/test_pricing_source.py": 7,
    "tests/test_project_map_parity.py": 4,
}
GIT_BASELINE_DATE = "2026-11-20"


def _patterns():
    pats = [(n, re.compile(re.escape(n), re.IGNORECASE)) for n in MAINTAINER_NAMES]
    pats += [(n, re.compile(r"\b" + re.escape(n) + r"\b", re.IGNORECASE))
             for n in WORD_BOUNDED]
    return pats


def _scan_tree(root):
    """Return list of (relpath, lineno, name, line) hits under root."""
    pats = _patterns()
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root)
            try:
                with open(full, "r", errors="replace") as fh:
                    for i, line in enumerate(fh, 1):
                        for name, pat in pats:
                            if pat.search(line):
                                hits.append((rel, i, name, line.rstrip()))
            except (OSError, UnicodeError):
                continue
    return hits


def _git_tracked_hits():
    """Matching-LINE count per git-tracked file, as a dict.

    Lines, not hits: a line naming two projects counts once, so the number is
    stable against someone rewording a sentence that already leaked. Returns
    None if git is unavailable or this is not a work tree — the caller skips
    rather than passing silently.
    """
    git = shutil.which("git")
    if not git:
        return None
    try:
        out = subprocess.run([git, "ls-files", "-z"], cwd=REPO,
                             capture_output=True, text=True, timeout=60)
    except (subprocess.SubprocessError, OSError):
        return None
    if out.returncode != 0:
        return None

    pats = _patterns()
    counts = {}
    for rel in (f for f in out.stdout.split("\0") if f):
        if rel == GIT_SELF_EXCLUDE:
            continue
        try:
            with open(os.path.join(REPO, rel), "r", errors="replace") as fh:
                n = 0
                for line in fh:
                    if any(pat.search(line) for _name, pat in pats):
                        n += 1
        except (OSError, UnicodeError):
            continue
        if n:
            counts[rel] = n
    return counts


def _pack_tarball(dest):
    """`npm pack` into dest; return the extracted 'package/' dir, or None if npm
    is unavailable / pack failed."""
    npm = shutil.which("npm")
    if not npm:
        return None
    try:
        out = subprocess.run(
            [npm, "pack", "--silent", "--pack-destination", dest],
            cwd=REPO, capture_output=True, text=True, timeout=180,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    if out.returncode != 0:
        return None
    tgz = sorted(glob.glob(os.path.join(dest, "*.tgz")))
    if not tgz:
        return None
    with tarfile.open(tgz[-1], "r:gz") as tf:
        try:
            tf.extractall(dest, filter="data")  # py>=3.12
        except TypeError:
            tf.extractall(dest)
    pkg = os.path.join(dest, "package")
    return pkg if os.path.isdir(pkg) else None


def _copy_allowlist(dest):
    """Fallback: copy exactly the package.json ``files`` allow-list into dest —
    the same set the tarball would contain. Returns the dest dir."""
    files = json.load(open(os.path.join(REPO, "package.json")))["files"]
    files = files + ["package.json", "README.md", "LICENSE"]
    cwd = os.getcwd()
    os.chdir(REPO)
    try:
        for pat in files:
            for src in glob.glob(pat):
                dst = os.path.join(dest, src)
                os.makedirs(os.path.dirname(dst) or dest, exist_ok=True)
                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                elif os.path.isfile(src):
                    shutil.copy2(src, dst)
    finally:
        os.chdir(cwd)
    return dest


class TestTarballNoMaintainerNames(unittest.TestCase):

    def test_shipped_package_has_zero_maintainer_names(self):
        tmp = tempfile.mkdtemp(prefix="burnctl-tarscan-")
        try:
            pkg = _pack_tarball(tmp)
            mode = "npm pack (real tarball)"
            if pkg is None:
                pkg = _copy_allowlist(os.path.join(tmp, "package"))
                mode = "files[] allow-list copy (npm unavailable)"
            # __pycache__ artifacts are build noise, not authored source; a name
            # can only enter a .pyc via a .py we already scan.
            for pyc_dir in glob.glob(os.path.join(pkg, "**", "__pycache__"),
                                     recursive=True):
                shutil.rmtree(pyc_dir, ignore_errors=True)

            hits = _scan_tree(pkg)
            report = "\n".join(
                f"  {rel}:{ln}  [{name}]  {text}" for rel, ln, name, text in hits
            )
            self.assertEqual(
                hits, [],
                f"\nMaintainer project name(s) leaked into the shipped package "
                f"[scan mode: {mode}]:\n{report}\n\n"
                f"These names must not ship. Genericize the offending line "
                f"(see docs/goals/GENERICIZE-PROJECT-MAP.md).",
            )
            # Guard against the scanner silently scanning nothing.
            self.assertTrue(
                any(f.endswith(".py") for f in
                    (os.path.join(dp, fn) for dp, _d, fs in os.walk(pkg) for fn in fs)),
                f"tarball scan found no .py files under {pkg} — scan is a no-op",
            )
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_git_tracked_names_only_shrink(self):
        """The git surface, which the tarball scan does NOT cover.

        `tests/` is not in package.json `files[]`, so nothing here reaches npm
        — but the git remote is public, and that is where the names are. This
        asserts the exposure never grows, and that shrinking it is recorded.
        """
        counts = _git_tracked_hits()
        if counts is None:
            self.skipTest("git unavailable or not a work tree")

        # Not a no-op: the baseline's biggest file must still be readable.
        self.assertIn(
            "CHANGELOG.md", counts,
            "git scan found no hits in CHANGELOG.md, which the "
            f"{GIT_BASELINE_DATE} baseline records as having 79 — the scan is "
            "reading nothing, or the file moved. Fix the scan before trusting "
            "a pass.")

        appeared = sorted(set(counts) - set(GIT_BASELINE))
        grew = sorted((f, GIT_BASELINE[f], counts[f]) for f in counts
                      if f in GIT_BASELINE and counts[f] > GIT_BASELINE[f])
        shrank = sorted((f, GIT_BASELINE[f], counts.get(f, 0))
                        for f in GIT_BASELINE if counts.get(f, 0) < GIT_BASELINE[f])

        problems = []
        if appeared:
            problems.append(
                "A maintainer project name entered a tracked file that had "
                "none. This repo's remote is PUBLIC and backup_master.sh "
                "pushes the current branch nightly, unreviewed:\n"
                + "\n".join("  NEW   %s  (%d lines)" % (f, counts[f])
                            for f in appeared))
        if grew:
            problems.append(
                "Maintainer-name lines increased:\n"
                + "\n".join("  GREW  %s  %d -> %d" % (f, was, now)
                            for f, was, now in grew))
        if shrank:
            problems.append(
                "Exposure shrank, which is good — now tighten GIT_BASELINE to "
                "the new numbers so the slack is not silently available to the "
                "next careless paste:\n"
                + "\n".join("  DOWN  %s  %d -> %d" % (f, was, now)
                            for f, was, now in shrank))

        self.assertEqual(
            problems, [],
            "\n\n" + "\n\n".join(problems)
            + f"\n\nBaseline frozen {GIT_BASELINE_DATE}: "
            f"{len(GIT_BASELINE)} files, {sum(GIT_BASELINE.values())} lines. "
            "This is a ratchet: the number may fall, never rise. Genericizing "
            "the history is a separate, human-owned decision — see "
            "docs/goals/GENERICIZE-PROJECT-MAP.md.")

    def test_git_baseline_is_not_a_blanket_exemption(self):
        """The ratchet must not quietly become an allow-everything list.

        A baseline that grew to cover the whole repo, or whose paths no longer
        exist, is an exemption wearing a measurement's clothes.
        """
        self.assertTrue(GIT_BASELINE, "GIT_BASELINE must not be empty")
        missing = [f for f in GIT_BASELINE
                   if not os.path.isfile(os.path.join(REPO, f))]
        self.assertEqual(
            missing, [],
            "GIT_BASELINE lists paths that no longer exist, so their entries "
            f"can never be retired: {missing}")
        self.assertNotIn(
            GIT_SELF_EXCLUDE, GIT_BASELINE,
            "the detector's own file is excluded from the scan, so it must not "
            "also carry a baseline entry")

    def test_name_list_is_nonempty_and_deduped(self):
        # A defensive regression: keeps the teeth from being neutered by an
        # accidental edit that empties or duplicates the list.
        all_names = MAINTAINER_NAMES + WORD_BOUNDED
        self.assertTrue(all_names, "MAINTAINER_NAMES must not be empty")
        lowered = [n.lower() for n in all_names]
        self.assertEqual(len(lowered), len(set(lowered)),
                         "duplicate names in MAINTAINER_NAMES/WORD_BOUNDED")


if __name__ == "__main__":
    unittest.main()

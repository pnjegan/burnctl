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

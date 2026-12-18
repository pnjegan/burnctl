"""Repo-root conftest: make the suite give the same result from any directory.

Why this exists. Parts of the suite address the repo by *relative* path --
tests/test_tarball_no_maintainer_names.py's allow-list fallback globs the
package.json ``files[]`` entries from the current directory, and the fresh-env
harness copies the shipped modules the same way. Run from the repo root they
pass; run as ``python3 -m pytest /path/to/burnctl/tests/`` from anywhere else
they failed with ``FileNotFoundError: 'work_timeline.py'`` -- a false red that
says nothing about the code under test.

Rather than rewrite those suites' path handling (a wide change to working,
guard-bearing tests for no behaviour gain), anchor the process once, here.
pytest imports the rootdir conftest before collection, so this runs before any
test or fixture that could care about the cwd.

No fixtures, no plugins, no sys.path surgery -- pytest's own rootdir insertion
already makes ``import db`` work.

One more anchor, for the same reason -- a result that depends on the machine.
burnctl reads a user's keyword map from ~/.burnctl/projects.json (db.py). A
developer who has one would have its keywords applied to the suite's fixture
paths, so a temp directory with "burnctl" in its name could be regrouped under
that developer's project. $BURNCTL_PROJECTS is pointed at a path that does not
exist, unless the caller already set it; tests of the file itself set their
own. Subprocess tests that build a clean environment with their own HOME are
unaffected either way.

Honest limit: this fixes the cwd, not the invocation. A bare ``python3 -m
pytest`` from an unrelated directory never finds this file (or pytest.ini) in
the first place, and so still collects nothing. Use ``bash scripts/check.sh``,
which resolves the repo from its own location and is cwd-proof by construction.
"""
import os

_REPO = os.path.dirname(os.path.abspath(__file__))

if os.path.realpath(os.getcwd()) != os.path.realpath(_REPO):
    os.chdir(_REPO)

os.environ.setdefault(
    "BURNCTL_PROJECTS",
    os.path.join(_REPO, "tests", "no-user-projects-file.json"))

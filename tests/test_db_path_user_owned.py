"""The database a fresh install creates belongs to the user, not to the package.

Why this exists. db.DB_PATH was computed purely from the installed module's own
location:

    DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "data", "usage.db")

and init_db() creates the file there. Resolving *reads* from the installed
location is deliberate and stays (4.6.0, `8a674e9`: burnctl finds its data
regardless of which directory you run it from). Creating *writes* there is the
bug, and it has two measured consequences:

  1. A global install cannot create its database at all. `npm i -g burnctl`
     lands under a root-owned prefix, so _open_or_create's makedirs + connect
     raise PermissionError for a non-root user on first run.
  2. Under `npx`, the package directory IS the npm cache, so the user's data is
     written to disposable storage. Observed on this machine before the fix:
     ~/.npm/_npx/<hash>/node_modules/burnctl/data/usage.db holding 6,983
     sessions, which an eviction or a version bump silently orphans. The same
     mechanism makes `work-timeline` print a real timeline from an empty
     directory, which daily_qa.py:213 scores DOD as a BUG-1 regression.

The fix must not relocate anybody's existing database -- the maintainer's live
81 MB file is at the package-local path, and so is every existing user's. So the
rule is read-compatible and create-safe, and these four invariants pin exactly
that boundary:

  1. No package-local DB yet  -> DB_PATH is under the user's HOME, never inside
     the package directory. (This is what was broken.)
  2. A package-local DB exists -> DB_PATH is still that file, untouched. (This
     is what a naive flip of the resolution order would have broken.)
  3. BURNCTL_DB overrides both, so a sandbox or an operator can place the file
     explicitly without monkey-patching.
  4. get_db_size_mb() measures the database actually in use rather than DB_PATH
     blindly, so it stops reporting 0 for a user whose DB is the ~/.burnctl one.

Each invariant runs in a subprocess against a COPIED package tree with its own
HOME, because DB_PATH is computed at import time from __file__ and the
environment -- monkey-patching the module in-process would test the patch
instead of the resolution.

Stdlib only; unittest.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The modules db.py needs to import cleanly on its own.
_NEEDED = ("db.py", "crypto.py", "config.py", "_version.py", "package.json")

_PROBE = (
    "import db, json, os;"
    "print(json.dumps({"
    "'DB_PATH': os.path.realpath(db.DB_PATH),"
    "'resolved': db.resolved_db_path(),"
    "'size_mb': db.get_db_size_mb()}))"
)


def _make_install(with_db=False):
    """A package directory holding db.py and its imports, plus a HOME beside it.

    Returns (pkg, home, env). HOME is a sibling of pkg, not a parent, so an
    assertion that DB_PATH is under HOME cannot pass merely by being under the
    install root.
    """
    root = tempfile.mkdtemp(prefix="burnctl-dbpath-")
    pkg = os.path.join(root, "pkg")
    home = os.path.join(root, "home")
    os.makedirs(pkg)
    os.makedirs(home)
    for name in _NEEDED:
        shutil.copy2(os.path.join(REPO, name), os.path.join(pkg, name))
    if with_db:
        os.makedirs(os.path.join(pkg, "data"))
        db_file = os.path.join(pkg, "data", "usage.db")
        # A real SQLite file, so resolved_db_path() can legitimately open it.
        conn = sqlite3.connect(db_file)
        conn.execute("CREATE TABLE marker (id INTEGER)")
        conn.commit()
        conn.close()
    env = {"PATH": os.environ.get("PATH", ""), "HOME": home,
           "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
    return root, pkg, home, env


def _probe(pkg, env):
    r = subprocess.run([sys.executable, "-c", _PROBE], cwd=pkg, env=env,
                       capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise AssertionError(f"probe failed: {r.stderr}")
    return json.loads(r.stdout.strip().splitlines()[-1])


class DbPathIsUserOwned(unittest.TestCase):

    def test_fresh_install_creates_outside_the_package(self):
        root, pkg, home, env = _make_install(with_db=False)
        try:
            info = _probe(pkg, env)
            self.assertFalse(
                info["DB_PATH"].startswith(os.path.realpath(pkg)),
                "DB_PATH is inside the package directory on a fresh install: "
                f"{info['DB_PATH']}. A root-owned global install cannot create "
                "it there, and under npx it lands in the disposable npm cache.")
            self.assertTrue(
                info["DB_PATH"].startswith(os.path.realpath(home)),
                f"DB_PATH is not under the user's HOME: {info['DB_PATH']}")
            # Nothing exists yet, so there is still nothing to resolve.
            self.assertIsNone(
                info["resolved"],
                f"fresh install resolved a DB that does not exist: {info['resolved']}")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_existing_package_local_db_is_still_used(self):
        root, pkg, home, env = _make_install(with_db=True)
        try:
            info = _probe(pkg, env)
            expected = os.path.realpath(os.path.join(pkg, "data", "usage.db"))
            self.assertEqual(
                info["DB_PATH"], expected,
                "an existing package-local DB must keep being used -- the "
                "maintainer's live 81 MB file and every existing user's DB are "
                "at this path, and relocating them silently would lose data.")
            self.assertEqual(os.path.realpath(info["resolved"]), expected)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_burnctl_db_env_overrides_both(self):
        root, pkg, home, env = _make_install(with_db=True)
        try:
            override = os.path.join(root, "elsewhere", "chosen.db")
            env = dict(env, BURNCTL_DB=override)
            info = _probe(pkg, env)
            self.assertEqual(
                info["DB_PATH"], os.path.realpath(override),
                "BURNCTL_DB must win over both the package-local DB and HOME")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_db_size_reports_the_database_in_use(self):
        """get_db_size_mb() stated 0 whenever the live DB was not DB_PATH."""
        root, pkg, home, env = _make_install(with_db=False)
        try:
            # Put a non-empty DB at the user-dir location only.
            user_db = os.path.join(home, ".burnctl", "data", "usage.db")
            os.makedirs(os.path.dirname(user_db))
            conn = sqlite3.connect(user_db)
            conn.execute("CREATE TABLE blob_holder (payload BLOB)")
            conn.execute("INSERT INTO blob_holder VALUES (?)", (b"x" * 200_000,))
            conn.commit()
            conn.close()
            info = _probe(pkg, env)
            self.assertEqual(os.path.realpath(info["resolved"]),
                             os.path.realpath(user_db))
            self.assertGreater(
                info["size_mb"], 0,
                "get_db_size_mb() reported 0 for a DB that exists and resolves "
                "-- it measured DB_PATH rather than the database in use")
        finally:
            shutil.rmtree(root, ignore_errors=True)


class DefaultDbPathGuards(unittest.TestCase):
    """The hardening around _default_db_path(), each case reproduced before the
    guard was written."""

    def _raw(self, pkg, env):
        return subprocess.run([sys.executable, "-c", _PROBE], cwd=pkg, env=env,
                              capture_output=True, text=True, timeout=30)

    def test_relative_burnctl_db_is_refused_not_silently_anchored_to_cwd(self):
        """os.path.abspath() would resolve it against the cwd, so one setting
        would name a different database from each directory."""
        root, pkg, home, env = _make_install(with_db=False)
        try:
            r = self._raw(pkg, dict(env, BURNCTL_DB="rel/usage.db"))
            self.assertNotEqual(r.returncode, 0,
                                "a relative BURNCTL_DB was accepted")
            self.assertIn("must be an absolute path", r.stderr)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_blank_burnctl_db_falls_through_to_the_normal_order(self):
        root, pkg, home, env = _make_install(with_db=True)
        try:
            info = _probe(pkg, dict(env, BURNCTL_DB="   "))
            self.assertEqual(info["DB_PATH"],
                             os.path.realpath(os.path.join(pkg, "data", "usage.db")))
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_a_directory_named_usage_db_is_not_taken_for_a_database(self):
        """os.path.exists() answered True for a directory, which then escaped as
        a raw sqlite3.OperationalError instead of UnusableDatabase."""
        root, pkg, home, env = _make_install(with_db=False)
        try:
            os.makedirs(os.path.join(pkg, "data", "usage.db"))
            info = _probe(pkg, env)
            self.assertTrue(
                info["DB_PATH"].startswith(os.path.realpath(home)),
                f"a directory was accepted as the DB: {info['DB_PATH']}")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_empty_home_does_not_put_the_database_at_the_filesystem_root(self):
        """HOME="" made expanduser("~/x") return "/x", so the DB landed at
        /.burnctl -- "Read-only file system" on a mac."""
        root, pkg, home, env = _make_install(with_db=False)
        try:
            info = _probe(pkg, dict(env, HOME=""))
            self.assertFalse(
                info["DB_PATH"].startswith("/.burnctl"),
                f"empty HOME placed the DB at the filesystem root: {info['DB_PATH']}")
        finally:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

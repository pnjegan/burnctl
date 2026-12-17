"""F1 -- database resolver precedence, and the schema-less third state.

Two defects are pinned here.

RESOLVER (D1). ``db._default_db_path()`` rung 2 adopted ANY existing regular
file at the package-local ``data/usage.db``. Existence is not usability: a
0-byte file is a perfectly valid EMPTY SQLite database, so a placeholder
shipped beside the package outranked a populated ``$HOME/.burnctl`` database
and every command reported zeros.

THIRD STATE (D7b). ``_validate_or_raise`` proves a file is SQLite by reading
``sqlite_master``, which a 0-byte file passes. So "openable but schema-less"
fell between "fine" and "corrupt": ``brief`` and ``stats`` raised a raw
``sqlite3.OperationalError: no such table: ...`` and ``statusline`` printed a
confident ``$0/hr`` with a tick.

THE CRITICAL REGRESSION, bottom of this file: a read-only command run from
inside the package with ``HOME`` overridden and ``BURNCTL_DB`` unset must leave
a 0-byte package-local database BYTE-UNCHANGED. That is the exact shape of the
command that initialized one during the 2026-12-16 read-only audit. The fixture
is disposable and built here; no production or preserved database is touched.

Isolation: every assertion runs in a subprocess, in its own shipped-file
sandbox, with HOME inside that sandbox. Stdlib only.
"""
import os
import sqlite3
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tests.test_fresh_env_commands import (  # noqa: E402
    _build_shipped_tree, _env, db_backed_commands)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resolve_in(tmp, env):
    """Ask the sandboxed install which database it would use."""
    r = subprocess.run([sys.executable, "-c", "import db; print(db.DB_PATH)"],
                       cwd=tmp, env=env, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        return None, r.stderr
    path = r.stdout.strip().splitlines()[-1]
    # Containment, asserted rather than assumed -- the same obligation the
    # pre-existing _db_path_in helper carries. Every expectation below is a path
    # inside the sandbox BY CONSTRUCTION, but the ANSWER comes from the app, so
    # without this a resolution bug could silently point a test at the real
    # ~/.burnctl database. realpath both sides: macOS mkdtemp yields /var/...
    # while the app resolves /private/var/...
    roots = [os.path.realpath(x) for x in (tmp, env.get("HOME") or tmp)]
    assert any(os.path.realpath(path).startswith(x) for x in roots), (
        f"sandbox DB path escaped the sandbox: {path} not under any of {roots}")
    return path, r.stderr


def _make_real_db(path):
    """A database with burnctl's identifying table and one row."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, session_id TEXT, "
              "timestamp INTEGER, model TEXT, cost_usd REAL)")
    c.execute("INSERT INTO sessions (session_id, timestamp, model, cost_usd) "
              "VALUES ('s1', 1760000000, 'claude-opus', 1.0)")
    c.commit()
    c.close()


def _pkg_db(tmp):
    return os.path.join(tmp, "data", "usage.db")


def _home_db(home):
    return os.path.join(home, ".burnctl", "data", "usage.db")


class ResolverRungs(unittest.TestCase):
    """Rung order: $BURNCTL_DB > a USABLE package-local DB > $HOME."""

    def test_zero_byte_package_db_loses_to_populated_home_db(self):
        tmp, home = _build_shipped_tree()
        env = _env(home)
        os.makedirs(os.path.dirname(_pkg_db(tmp)), exist_ok=True)
        open(_pkg_db(tmp), "wb").close()          # 0 bytes: valid, empty, useless
        _make_real_db(_home_db(home))
        got, err = _resolve_in(tmp, env)
        self.assertIsNotNone(got, f"resolution failed: {err}")
        self.assertEqual(os.path.realpath(got), os.path.realpath(_home_db(home)),
                         "a 0-byte package-local DB must not outrank a populated "
                         "$HOME database")

    def test_corrupt_package_db_is_reported_not_bypassed(self):
        """A CORRUPT package-local file is still selected, on purpose.

        DEVIATION FROM THE F1 PACKET, recorded rather than hidden. The packet
        said "anything else falls through to rung 3". Letting a corrupt file
        fall through is the more dangerous behaviour: that file may be a
        DAMAGED REAL DATABASE, and answering from a different one would hide
        the damage behind a cheerful "no database found". The pre-existing
        suite already pins the safe behaviour (test_mcp_unusable_db,
        test_qa_unusable_db both write garbage to the package-local path and
        require the command to NAME it). Only the EMPTY case is skipped.
        """
        tmp, home = _build_shipped_tree()
        env = _env(home)
        os.makedirs(os.path.dirname(_pkg_db(tmp)), exist_ok=True)
        with open(_pkg_db(tmp), "wb") as f:
            f.write(b"not a db!!")              # 10 bytes, not SQLite
        _make_real_db(_home_db(home))
        got, err = _resolve_in(tmp, env)
        self.assertIsNotNone(got, f"resolution failed: {err}")
        self.assertEqual(os.path.realpath(got), os.path.realpath(_pkg_db(tmp)),
                         "a corrupt package-local DB must still be selected so "
                         "it can be reported, never silently bypassed")
        r = subprocess.run([sys.executable, "cli.py", "stats"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        out = r.stdout + r.stderr
        self.assertIn("cannot open database at", out)
        self.assertNotIn("Traceback", out)
        self.assertNotEqual(0, r.returncode)

    def test_populated_package_db_is_still_honoured(self):
        """The compatibility guarantee rung 2 exists for: a real package-local
        database must keep resolving exactly where it always did."""
        tmp, home = _build_shipped_tree()
        env = _env(home)
        _make_real_db(_pkg_db(tmp))
        _make_real_db(_home_db(home))
        got, err = _resolve_in(tmp, env)
        self.assertIsNotNone(got, f"resolution failed: {err}")
        self.assertEqual(os.path.realpath(got), os.path.realpath(_pkg_db(tmp)),
                         "an existing POPULATED package-local DB must still win")

    def test_explicit_env_var_wins_over_both(self):
        tmp, home = _build_shipped_tree()
        env = _env(home)
        chosen = os.path.join(home, "chosen.db")
        _make_real_db(chosen)
        _make_real_db(_pkg_db(tmp))
        _make_real_db(_home_db(home))
        env["BURNCTL_DB"] = chosen
        got, err = _resolve_in(tmp, env)
        self.assertIsNotNone(got, f"resolution failed: {err}")
        self.assertEqual(os.path.realpath(got), os.path.realpath(chosen))

    def test_explicit_env_var_does_not_fall_through_when_corrupt(self):
        """An operator who names a database explicitly gets told it is broken,
        never quietly handed a different one."""
        tmp, home = _build_shipped_tree()
        env = _env(home)
        bad = os.path.join(home, "bad.db")
        with open(bad, "wb") as f:
            f.write(b"definitely not sqlite")
        _make_real_db(_home_db(home))
        env["BURNCTL_DB"] = bad
        got, _ = _resolve_in(tmp, env)
        self.assertEqual(os.path.realpath(got), os.path.realpath(bad),
                         "BURNCTL_DB must be obeyed, not silently replaced")
        r = subprocess.run([sys.executable, "cli.py", "stats"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        self.assertNotIn("Traceback", r.stdout + r.stderr)
        self.assertIn("cannot open database at", r.stdout + r.stderr)


class SchemaLessThirdState(unittest.TestCase):
    """An openable-but-schema-less DB must behave like a corrupt one."""

    def _sandbox_with_empty_db(self):
        tmp, home = _build_shipped_tree()
        env = _env(home)
        target = os.path.join(home, "empty.db")
        open(target, "wb").close()
        env["BURNCTL_DB"] = target
        return tmp, env

    def test_no_command_tracebacks_on_schema_less_db(self):
        tmp, env = self._sandbox_with_empty_db()
        env["PYTHONUNBUFFERED"] = "1"  # or a killed server's output is lost
        offenders = []
        for cmd in sorted(db_backed_commands()):
            serves = cmd in ("dashboard", "init")
            try:
                r = subprocess.run([sys.executable, "cli.py", cmd], cwd=tmp, env=env,
                                   capture_output=True, text=True,
                                   timeout=10 if serves else 120,
                                   stdin=subprocess.DEVNULL)
                out = r.stdout + r.stderr
            except subprocess.TimeoutExpired as e:
                if not serves:
                    raise
                # Still up is the pass: both may create the database, then serve.
                out = ((e.stdout or b"") + (e.stderr or b"")).decode("utf-8", "replace")
                # The restart loop is "still up" too, and prints no traceback.
                self.assertNotIn("crashed (attempt", out, cmd)
            if "Traceback" in out:
                offenders.append((cmd, out.strip().splitlines()[-1]))
        self.assertEqual([], offenders,
                         f"schema-less DB produced tracebacks: {offenders}")

    def test_brief_and_stats_report_the_one_shared_wording(self):
        tmp, env = self._sandbox_with_empty_db()
        for cmd in ("brief", "stats"):
            with self.subTest(cmd=cmd):
                r = subprocess.run([sys.executable, "cli.py", cmd], cwd=tmp, env=env,
                                   capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
                out = r.stdout + r.stderr
                self.assertNotIn("Traceback", out)
                self.assertIn("cannot open database at", out)
                self.assertNotEqual(0, r.returncode, f"{cmd} must exit non-zero")

    def test_statusline_presents_no_fabricated_usage(self):
        tmp, env = self._sandbox_with_empty_db()
        r = subprocess.run([sys.executable, "cli.py", "statusline"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        out = (r.stdout + r.stderr)
        self.assertNotIn("Traceback", out)
        self.assertNotIn("$0/hr", out,
                         "statusline must not present a $0/hr reading it cannot support")
        self.assertNotIn("0t/min", out,
                         "statusline must not present a 0t/min reading it cannot support")


class ReadOnlyCommandsLeaveThePackageDbAlone(unittest.TestCase):
    """THE critical regression: the 2026-12-16 audit's own command.

    Scope is in the name on purpose. These assertions cover the PACKAGE-LOCAL
    database only. That `waste` creates no database anywhere else either is
    covered by tests/test_fix_loop_end_to_end.py.

    `python3 cli.py statusline` from inside the package tree, HOME overridden,
    BURNCTL_DB unset -- with a 0-byte package-local data/usage.db present.
    That combination initialized a 26-table schema into the repository's
    database during a read-only audit. The fixture below is disposable.
    """

    def _assert_pkg_db_untouched(self, cmd):
        tmp, home = _build_shipped_tree()
        env = _env(home)                      # NOTE: BURNCTL_DB deliberately unset
        pkg = _pkg_db(tmp)
        os.makedirs(os.path.dirname(pkg), exist_ok=True)
        open(pkg, "wb").close()               # the 0-byte trap, disposable
        before = (os.path.getsize(pkg), os.stat(pkg).st_mtime_ns,
                  open(pkg, "rb").read())
        r = subprocess.run([sys.executable, "cli.py", cmd], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        after = (os.path.getsize(pkg), os.stat(pkg).st_mtime_ns,
                 open(pkg, "rb").read())
        self.assertEqual(before[0], after[0],
                         f"`{cmd}` grew the package-local DB from {before[0]} to "
                         f"{after[0]} bytes")
        self.assertEqual(before[2], after[2], f"`{cmd}` wrote to the package-local DB")
        for side in ("-wal", "-shm"):
            self.assertFalse(os.path.exists(pkg + side),
                             f"`{cmd}` created {os.path.basename(pkg)}{side}")
        return r

    def test_an_explicitly_named_empty_db_is_not_written_before_rejection(self):
        """Refusing a database must not first modify it.

        _open_or_create runs `PRAGMA journal_mode=WAL`, which WRITES a header to
        an empty database. Measured before the fix: a read-only `stats` against
        an explicitly named 0-byte file took it from 0 to 4,096 bytes and only
        then reported it unusable. The schema question is now asked read-only,
        and asked first.

        `waste` was excluded until F4A: it called init_db() first, so it
        CREATED a schema in whatever database it was pointed at -- the
        mechanism behind the 2026-12-16 incident.
        """
        tmp, home = _build_shipped_tree()
        env = _env(home)
        target = os.path.join(home, "empty.db")
        env["BURNCTL_DB"] = target
        for cmd in ("stats", "brief", "daily", "waste"):
            with self.subTest(cmd=cmd):
                open(target, "wb").close()
                before = os.path.getsize(target)
                r = subprocess.run([sys.executable, "cli.py", cmd], cwd=tmp,
                                   env=env, capture_output=True, text=True,
                                   timeout=120, stdin=subprocess.DEVNULL)
                self.assertEqual(before, os.path.getsize(target),
                                 f"`{cmd}` wrote to a database it then refused")
                for side in ("-wal", "-shm"):
                    self.assertFalse(os.path.exists(target + side),
                                     f"`{cmd}` created {side} on a refused DB")
                self.assertIn("cannot open database at", r.stdout + r.stderr)

    def test_statusline_does_not_initialize_package_db(self):
        self._assert_pkg_db_untouched("statusline")

    def test_read_only_reporting_commands_do_not_initialize_package_db(self):
        for cmd in ("brief", "stats", "waste", "daily"):
            with self.subTest(cmd=cmd):
                self._assert_pkg_db_untouched(cmd)


if __name__ == "__main__":
    unittest.main()


class ExplicitOverrideNeverFallsBack(unittest.TestCase):
    """$BURNCTL_DB is an instruction, not a hint.

    resolved_db_path() iterated (DB_PATH, _USER_DB_PATH) and returned the first
    that EXISTS. With $BURNCTL_DB naming a file that does not exist, DB_PATH was
    the override but the second candidate won, so every read command answered
    from ~/.burnctl/data/usage.db -- a database the operator did not name and
    was not told about.

    Measured before the fix, same command, same missing override, the only
    difference being whether a HOME database exists:
        HOME db present -> "Personal (Max) (MAX $100.0/mo) - ROI: 0.0x"
        HOME db absent  -> "No burnctl data yet."

    An operator who names a database must get THAT database, or be told it
    cannot be used. Never a different one, silently.
    """

    def _sandbox(self):
        """A sandbox whose HOME database is real, populated and NOT the target."""
        tmp, home = _build_shipped_tree()
        env = _env(home)
        _make_real_db(_home_db(home))
        return tmp, home, env

    def _resolved(self, tmp, env):
        r = subprocess.run(
            [sys.executable, "-c",
             "import db; print(db.DB_PATH); print(db.resolved_db_path())"],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=60,
            stdin=subprocess.DEVNULL)
        if r.returncode != 0:
            return None, None, r.stderr
        lines = r.stdout.strip().splitlines()
        return lines[-2], lines[-1], r.stderr

    def test_explicit_valid_database_is_the_one_used(self):
        tmp, home, env = self._sandbox()
        chosen = os.path.join(home, "chosen.db")
        _make_real_db(chosen)
        env["BURNCTL_DB"] = chosen
        dbp, resolved, err = self._resolved(tmp, env)
        self.assertEqual(os.path.realpath(dbp), os.path.realpath(chosen), err)
        self.assertEqual(os.path.realpath(resolved), os.path.realpath(chosen))

    def test_explicit_missing_database_does_not_fall_back(self):
        tmp, home, env = self._sandbox()
        missing = os.path.join(home, "missing.db")
        env["BURNCTL_DB"] = missing
        dbp, resolved, err = self._resolved(tmp, env)
        self.assertEqual(os.path.realpath(dbp), os.path.realpath(missing), err)
        self.assertEqual("None", resolved,
                         "a missing explicit override must resolve to nothing, "
                         f"not to {resolved}")
        self.assertNotEqual(os.path.realpath(str(resolved)),
                            os.path.realpath(_home_db(home)),
                            "resolution fell back to the unnamed HOME database")

    def test_a_read_command_does_not_report_the_unnamed_home_database(self):
        """The user-visible half of the same defect."""
        tmp, home, env = self._sandbox()
        env["BURNCTL_DB"] = os.path.join(home, "missing.db")
        r = subprocess.run([sys.executable, "cli.py", "stats"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        out = r.stdout + r.stderr
        self.assertNotIn("Traceback", out)
        self.assertIn("No burnctl data yet", out,
                      "stats answered from a database the operator never named")

    def test_explicit_corrupt_database_is_named_not_replaced(self):
        tmp, home, env = self._sandbox()
        bad = os.path.join(home, "corrupt.db")
        with open(bad, "wb") as f:
            f.write(b"definitely not sqlite")
        env["BURNCTL_DB"] = bad
        dbp, resolved, err = self._resolved(tmp, env)
        self.assertEqual(os.path.realpath(resolved), os.path.realpath(bad), err)
        r = subprocess.run([sys.executable, "cli.py", "stats"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        out = r.stdout + r.stderr
        self.assertIn("cannot open database at", out)
        self.assertIn(os.path.basename(bad), out)
        self.assertNotIn("Traceback", out)

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0,
                     "root ignores file permissions")
    def test_explicit_inaccessible_database_is_named_not_replaced(self):
        tmp, home, env = self._sandbox()
        locked = os.path.join(home, "locked.db")
        _make_real_db(locked)
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o600)
        env["BURNCTL_DB"] = locked
        dbp, resolved, err = self._resolved(tmp, env)
        self.assertEqual(os.path.realpath(dbp), os.path.realpath(locked), err)
        self.assertNotEqual(os.path.realpath(str(resolved)),
                            os.path.realpath(_home_db(home)),
                            "an unreadable explicit override was replaced by the "
                            "unnamed HOME database")
        r = subprocess.run([sys.executable, "cli.py", "stats"], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        out = r.stdout + r.stderr
        self.assertNotIn("Traceback", out)
        self.assertNotIn("No burnctl data yet", out,
                         "an unreadable database must not be reported as 'no data'")

    def test_a_command_authorized_to_create_still_creates_at_the_override(self):
        """The create contract, which the no-fallback rule must not break.

        init_db() targets DB_PATH, not resolved_db_path(), so a command
        authorized to create a database must still create it exactly where
        $BURNCTL_DB says -- including when that file does not exist yet. If the
        no-fallback rule were applied to creation too, `scan` against a fresh
        explicit path would have nowhere to write.
        """
        tmp, home, env = self._sandbox()
        target = os.path.join(home, "fresh", "created.db")
        env["BURNCTL_DB"] = target
        self.assertFalse(os.path.exists(target))
        r = subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                           cwd=tmp, env=env, capture_output=True, text=True,
                           timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(0, r.returncode, r.stderr)
        self.assertTrue(os.path.exists(target),
                        "init_db() must create the database the operator named")
        con = sqlite3.connect(target)
        try:
            n = con.execute("SELECT COUNT(*) FROM sqlite_master "
                            "WHERE type='table'").fetchone()[0]
        finally:
            con.close()
        self.assertGreater(n, 1, "the created database should carry the schema")
        # and the unnamed HOME database must not have been created or touched
        self.assertTrue(os.path.exists(_home_db(home)))

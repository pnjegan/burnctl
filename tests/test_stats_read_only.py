"""`burnctl stats` is a read.

Audit BURNCTL-STATE-2026-12-01 section C: cli.py's stats path called
scan_all(), so a command documented and used as a read mutated the DB
("[scanner] Scanned 404 files, 50 new rows added" on a plain `stats`). A read
that writes cannot be run while a scan is running, cannot be trusted mid-
incident, and hides when the data it prints was actually collected.

These tests run the shipped tree in the fresh-install sandbox (temp HOME, no
real DB) and compare the DB file byte-for-byte across a `stats` run. The
sandbox is seeded with a real JSONL transcript so a scan WOULD have ingested
rows: the no-write assertion cannot pass just because there was nothing to
find -- test_scan_would_have_ingested_rows proves the same fixture does get
ingested by `scan`.
"""
import hashlib
import json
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

from tests.test_fresh_env_commands import (  # noqa: E402
    _build_shipped_tree, _db_path_in, _env)

SESSION = "11111111-2222-3333-4444-555555555555"


def _seed_jsonl(home):
    """One usage-bearing transcript under the sandbox HOME, laid out as Claude
    Code writes them: ~/.claude/projects/<encoded-cwd>/<session>.jsonl. The
    project cwd is inside the sandbox, so nothing outside it is referenced."""
    work = os.path.join(home, "work", "demoproj")
    encoded = work.replace("/", "-")
    d = os.path.join(home, ".claude", "projects", encoded)
    os.makedirs(d, exist_ok=True)
    rec = {
        "type": "assistant",
        "sessionId": SESSION,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
        "cwd": work,
        "message": {
            "id": "msg_stats_readonly_1",
            "model": "claude-sonnet-5-5",
            "usage": {
                "input_tokens": 1200,
                "output_tokens": 340,
                "cache_read_input_tokens": 5000,
                "cache_creation_input_tokens": 2000,
            },
        },
    }
    with open(os.path.join(d, SESSION + ".jsonl"), "w") as fh:
        fh.write(json.dumps(rec) + "\n")


def _sandbox():
    """Shipped tree + seeded transcript + a created, empty DB."""
    tmp, home = _build_shipped_tree()
    _seed_jsonl(home)
    env = _env(home)
    subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                   cwd=tmp, env=env, capture_output=True, timeout=60, check=True)
    return tmp, home, env, _db_path_in(tmp, env)


def _run(tmp, env, *args, timeout=120):
    with open(os.devnull, "rb") as dn:
        return subprocess.run([sys.executable, "cli.py", *args], cwd=tmp, env=env,
                              stdin=dn, capture_output=True, text=True, timeout=timeout)


def _state(db_path):
    """Everything a write would move: the file bytes and the side files."""
    out = {}
    for suffix in ("", "-wal", "-shm"):
        p = db_path + suffix
        out[suffix] = (hashlib.sha256(open(p, "rb").read()).hexdigest()
                       if os.path.exists(p) else None)
    return out


def _rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return (conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM scan_state").fetchone()[0])
    finally:
        conn.close()


class StatsIsReadOnly(unittest.TestCase):

    def test_stats_does_not_change_the_db(self):
        tmp, home, env, dbp = _sandbox()
        try:
            before, rows_before = _state(dbp), _rows(dbp)
            p = _run(tmp, env, "stats")
            after, rows_after = _state(dbp), _rows(dbp)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(before, after, "stats changed the DB file")
            self.assertEqual(rows_before, rows_after, "stats added rows")
            self.assertNotIn("[scanner]", p.stdout + p.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_stats_reports_when_the_data_was_collected(self):
        tmp, home, env, dbp = _sandbox()
        try:
            out = _run(tmp, env, "stats").stdout
            # Never scanned yet: say so, and name the command that would.
            self.assertIn("last scan", out.lower())
            self.assertIn("burnctl scan", out)
            # After a scan, the same line carries the real recorded time.
            _run(tmp, env, "scan", timeout=180)
            out2 = _run(tmp, env, "stats").stdout
            self.assertIn("last scan", out2.lower())
            self.assertNotIn("never", out2.lower().split("last scan", 1)[1][:40])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_scan_would_have_ingested_rows(self):
        # Proves the fixture is live: `scan` DOES write, so the two tests above
        # are not passing on an empty sandbox.
        tmp, home, env, dbp = _sandbox()
        try:
            self.assertEqual(_rows(dbp)[0], 0)
            p = _run(tmp, env, "scan", timeout=180)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertGreater(_rows(dbp)[0], 0, p.stdout + p.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()

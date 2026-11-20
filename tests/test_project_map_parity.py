"""Behaviour-parity guard for GENERICIZE-PROJECT-MAP (A4).

Emptying config.PROJECT_MAP must NOT change what a maintainer with a populated
DB sees, and must give a fresh user a clean empty map that auto-discovery fills.
Two invariants pin that:

  1. The runtime project map is sourced from the DB (account_projects). When the
     table has rows, get_project_map_config() returns THOSE rows and ignores
     config.PROJECT_MAP entirely — so emptying the config seed is a no-op for
     anyone whose DB is already populated (the maintainer, by construction).

  2. When the table is empty (a fresh install), the config fallback is now an
     EMPTY map — never a maintainer's names.

Plus a guard on why_limit's mask-all-by-default policy: --reveal is byte-identical
to the real names (what a DB owner uses), and the default masks every real name.

Stdlib only; unittest.
"""
import os
import sqlite3
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import db          # noqa: E402
import config      # noqa: E402
import why_limit   # noqa: E402


def _conn_with_account_projects(rows):
    """In-memory DB exposing the columns get_project_map_config() reads."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE account_projects ("
        " account_id TEXT, project_name TEXT, keywords TEXT,"
        " PRIMARY KEY (account_id, project_name))"
    )
    conn.executemany(
        "INSERT INTO account_projects (account_id, project_name, keywords) "
        "VALUES (?, ?, ?)", rows,
    )
    conn.commit()
    return conn


class TestProjectMapParity(unittest.TestCase):

    def test_config_seed_is_empty(self):
        # The shipped seed carries no maintainer names.
        self.assertEqual(config.PROJECT_MAP, {},
                         "config.PROJECT_MAP must ship empty")

    def test_populated_db_wins_over_config(self):
        """Maintainer parity: with DB rows present, the map comes from the DB and
        is unaffected by config.PROJECT_MAP being empty."""
        conn = _conn_with_account_projects([
            ("personal_max", "WealthOS", '["wealth-journal", "wealth-tracker"]'),
            ("personal_max", "Narthex", '["narthex"]'),
        ])
        try:
            result = db.get_project_map_config(conn)
        finally:
            conn.close()
        self.assertEqual(result, {
            "WealthOS": {"keywords": ["wealth-journal", "wealth-tracker"],
                         "account": "personal_max"},
            "Narthex": {"keywords": ["narthex"], "account": "personal_max"},
        })

    def test_empty_db_falls_back_to_empty_config(self):
        """Fresh user: empty table -> empty map (never maintainer names)."""
        conn = _conn_with_account_projects([])
        try:
            result = db.get_project_map_config(conn)
        finally:
            conn.close()
        self.assertEqual(result, {},
                         "fresh install must resolve to an EMPTY project map")

    # ── why_limit mask-all-by-default policy ──
    def test_reveal_is_identity(self):
        mm = {}
        self.assertEqual(why_limit._mask_project("MyRealProject", mm, reveal=True),
                         "MyRealProject")

    def test_default_masks_every_real_name_stably(self):
        mm = {}
        a = why_limit._mask_project("Alpha", mm, reveal=False)
        b = why_limit._mask_project("Beta", mm, reveal=False)
        a2 = why_limit._mask_project("Alpha", mm, reveal=False)
        self.assertTrue(a.startswith("Project "), a)
        self.assertTrue(b.startswith("Project "), b)
        self.assertNotEqual(a, b, "distinct projects must get distinct masks")
        self.assertEqual(a, a2, "same project must map to a stable mask")
        # The real name never appears in a masked label.
        self.assertNotIn("Alpha", a)

    def test_other_and_unknown_are_browser_unmatched(self):
        mm = {}
        for n in ("Other", "Unknown"):
            self.assertEqual(why_limit._mask_project(n, mm, reveal=False),
                             "Browser / Unmatched")
        self.assertEqual(why_limit._mask_project("", mm, reveal=False), "Unknown")


if __name__ == "__main__":
    unittest.main()

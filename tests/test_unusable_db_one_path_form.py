"""The unusable-DB message names one path, in one form.

The independent verifier of a4f8b68..a04fcf7 found the wording shared but the
PATH not: brief/stats/daily printed an absolute path while
block/burnrate/coach/loops/why-limit/work-timeline/fix-rules printed a
relative `data/usage.db`. The cause was duplicated resolution -- burn_rate.py
carried `DB_DEFAULT = "data/usage.db"` and its own candidate order, and each
audit module's load_db() carried its own copy of the same list.

A message that names a different path per command cannot be acted on: the
reader cannot tell whether two commands disagree about the file or merely
about how to print it.

Asserted here: across EVERY DB-backed command, the message line is byte-
identical, and the path in it is absolute and is the one db.resolved_db_path()
reports.
"""
import os
import re
import shutil
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

from tests.test_fresh_env_commands import (  # noqa: E402
    _run_command_corrupt, db_backed_commands)


def _message_line(out):
    for line in out.splitlines():
        if "cannot open database at" in line:
            return line.strip()
    return None


class OnePathForm(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import concurrent.futures
        cmds = db_backed_commands()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            cls.results = {r[0]: r for r in ex.map(_run_command_corrupt, cmds)}

    def test_message_is_identical_across_db_backed_commands(self):
        lines = {}
        for cmd, (_c, _rc, _tb, out) in self.results.items():
            line = _message_line(out)
            self.assertIsNotNone(line, f"{cmd} printed no message: {out!r}")
            lines.setdefault(line, []).append(cmd)
        # Each sandbox has its own temp dir, so compare the message with the
        # sandbox path masked out -- what must not vary is the FORM.
        forms = {}
        for line, cmds in lines.items():
            form = re.sub(r"/tmp/[^/]+/", "<sandbox>/", line)
            forms.setdefault(form, []).extend(cmds)
        self.assertEqual(
            len(forms), 1,
            "commands disagree on the message form: "
            + "; ".join(f"{f!r} <- {sorted(c)}" for f, c in forms.items()))
        self.assertEqual(
            list(forms)[0],
            "burnctl: cannot open database at <sandbox>/data/usage.db: "
            "file is not a database")

    def test_path_in_the_message_is_absolute(self):
        for cmd, (_c, _rc, _tb, out) in self.results.items():
            line = _message_line(out)
            m = re.search(r"cannot open database at (.+): ", line)
            self.assertIsNotNone(m, line)
            self.assertTrue(os.path.isabs(m.group(1)),
                            f"{cmd} printed a relative path: {m.group(1)!r}")

    def test_burn_rate_defers_to_the_one_resolver(self):
        # burn_rate.resolve_db_path() must not carry its own candidate order:
        # with no explicit path it answers with db.resolved_db_path()'s result,
        # absolute.
        import burn_rate
        import db
        resolved = burn_rate.resolve_db_path()
        expected = db.resolved_db_path()
        if expected is None:
            self.assertIsNone(resolved)
        else:
            self.assertEqual(resolved, os.path.abspath(expected))
        # An explicitly passed path still wins (callers that already resolved).
        self.assertEqual(burn_rate.resolve_db_path(__file__),
                         os.path.abspath(__file__))


if __name__ == "__main__":
    unittest.main()

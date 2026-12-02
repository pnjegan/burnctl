"""One command list, three readers.

Audit BURNCTL-STATE-2026-12-01 section C "Documentation drift": the project
kept three hand-maintained command lists that disagreed --
bin/burnctl.js:60-103 (the help an npm user sees), cli.py's HELP_TEXT, and
cli.py's dispatch dict. 14 commands were missing from the npm help and 8 from
HELP_TEXT, and nothing reconciled them.

cli.COMMANDS is now the single list: name -> (handler, one-line description).
Both help outputs are rendered from it, and these tests fail the day a command
is added to the dispatch without a description, or a help text grows an entry
that no longer dispatches.
"""
import os
import re
import shutil
import subprocess
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import cli  # noqa: E402


def _run(*args, cwd=REPO):
    with open(os.devnull, "rb") as dn:
        return subprocess.run(list(args), cwd=cwd, stdin=dn, capture_output=True,
                              text=True, timeout=60)


def _tokens(help_text, marker, prefix=""):
    """The command column of one help listing: the lines after `marker`, up to
    the blank line that ends the block. Slicing at the marker is what keeps
    node's "Dashboard mode" block (whose lines also begin `burnctl `) out."""
    lines = help_text.splitlines()
    for i, line in enumerate(lines):
        if marker in line:
            break
    else:
        raise AssertionError(f"marker {marker!r} not in help")
    out = set()
    for line in lines[i + 1:]:
        if not line.strip():
            break
        m = re.match(r"^\s{2,}" + prefix
                     + r"([a-z][a-z0-9-]*(?: [a-z][a-z0-9-]*)?)\s{2,}\S", line)
        if m:
            out.add(m.group(1))
    return out


class OneCommandList(unittest.TestCase):

    def test_every_dispatched_command_has_a_description(self):
        self.assertTrue(cli.COMMANDS)
        for name, entry in cli.COMMANDS.items():
            handler, desc = entry
            self.assertTrue(callable(handler), name)
            self.assertTrue(desc and not desc[0].islower(), f"{name}: {desc!r}")
            self.assertLessEqual(len(desc), 80, f"{name}: description too long")
        # The two-word dispatch paths are part of the same list, not a fourth
        # one kept somewhere else.
        for name in ("fix add", "fix apply", "admin prune-scan-state"):
            self.assertIn(name, cli.COMMANDS)

    def test_cli_help_is_the_dict(self):
        p = _run(sys.executable, "cli.py", "--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(_tokens(p.stdout, "Commands:"), set(cli.COMMANDS))

    def test_npm_help_is_the_dict(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        p = _run("node", "bin/burnctl.js", "--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(_tokens(p.stdout, "Subcommands", r"burnctl "),
                         set(cli.COMMANDS))

    def test_the_two_helps_agree(self):
        if not shutil.which("node"):
            self.skipTest("node not installed")
        a = _tokens(_run(sys.executable, "cli.py", "--help").stdout, "Commands:")
        b = _tokens(_run("node", "bin/burnctl.js", "--help").stdout, "Subcommands",
                    r"burnctl ")
        self.assertEqual(a, b)

    def test_dispatch_uses_the_same_dict(self):
        # Nothing is executed here: running `cli.py keys` or `cli.py scan` to
        # probe dispatch would touch the real DB. The tie to the real
        # dispatcher is structural instead.
        #
        # 1. The single-word keys are exactly what the fresh-install harness
        #    discovers from the dispatch literal and runs for real.
        from tests.test_fresh_env_commands import discover_commands
        single = {k for k in cli.COMMANDS if " " not in k}
        self.assertEqual(single, set(discover_commands()))
        # 2. Every two-word key has a dispatch branch for its first word.
        import inspect
        dispatch_src = inspect.getsource(cli._dispatch)
        for name in (k for k in cli.COMMANDS if " " in k):
            head, sub = name.split(" ", 1)
            self.assertIn(f'cmd == "{head}"', dispatch_src, name)
            self.assertIn(f'"{sub}"', dispatch_src, name)


if __name__ == "__main__":
    unittest.main()

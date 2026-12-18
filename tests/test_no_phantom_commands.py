"""No shipped text tells a user to run a command that does not exist.

THE DEFECT. Every scan that met an oversized transcript line ended with

    [scanner] Skipped oversized content in N Claude Code file(s)
    (run `burnctl doctor` for details)

and there is no `doctor` command: `burnctl doctor` prints "Unknown command".
The one place a user was pointed for an explanation was a dead end.

THE GUARD. Every file package.json ships is read, and each place it spells a
burnctl invocation the way a user would type it must name a command that
cli.COMMANDS dispatches. Three spellings count as an invocation:

    `burnctl <word>`             a backticked command
    run 'burnctl <word>'         a quoted instruction after run/try
    python3 cli.py <word>        the from-a-checkout form

Prose such as "burnctl must be installed" or "Run burnctl from the same
machine" matches none of them. That is also the limit of this guard: an
instruction written with no quoting at all ("Run burnctl doctor") is not
checked, because nothing separates it from prose. The non-vacuity test below
proves the matcher does catch the sentence that shipped.
"""
import ast
import glob
import json
import os
import re
import sys
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO not in sys.path:
    sys.path.insert(0, REPO)

import cli  # noqa: E402

_INVOCATION = re.compile(
    r"(?:`(?:npx )?burnctl"
    r"|\b(?:[Rr]un|[Tt]ry)(?: with)? ['\"](?:npx )?burnctl"
    r"|python3 cli\.py)"
    r" ([a-z][a-z0-9-]*)")

# What the node launcher handles itself before cli.py is reached.
_LAUNCHER_ONLY = {"help", "version"}


def _first_words():
    return {name.split()[0] for name in cli.COMMANDS} | _LAUNCHER_ONLY


def phantom_commands(text):
    """Command words `text` tells a user to run that do not dispatch."""
    known = _first_words()
    return [m.group(1) for m in _INVOCATION.finditer(text)
            if m.group(1) not in known]


def _shipped_files():
    with open(os.path.join(REPO, "package.json")) as fh:
        entries = json.load(fh)["files"]
    out = set()
    for entry in entries:
        full = os.path.join(REPO, entry)
        if os.path.isdir(full):
            for d, _dirs, names in os.walk(full):
                out.update(os.path.join(d, n) for n in names)
        else:
            out.update(p for p in glob.glob(full, recursive=True)
                       if os.path.isfile(p))
    return sorted(p for p in out
                  if p.endswith((".py", ".js", ".html", ".md", ".sh"))
                  and "__pycache__" not in p)


def _texts(path):
    """(line, text) for everything in `path` a user could be shown: the string
    constants of a Python file, every line of anything else."""
    with open(path, errors="replace") as fh:
        src = fh.read()
    if path.endswith(".py"):
        return [(n.lineno, n.value) for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return list(enumerate(src.splitlines(), 1))


class NoPhantomCommands(unittest.TestCase):

    def test_shipped_files_name_only_commands_that_exist(self):
        files = _shipped_files()
        self.assertIn(os.path.join(REPO, "scanner.py"), files,
                      "the walk must cover the file the defect lived in")
        bad = []
        for path in files:
            for line, text in _texts(path):
                for word in phantom_commands(text):
                    bad.append(f"{os.path.relpath(path, REPO)}:{line}: "
                               f"`burnctl {word}` is not a command")
        self.assertEqual([], bad, "\n" + "\n".join(bad))

    def test_the_matcher_catches_the_sentence_that_shipped(self):
        shipped = ("Claude Code file(s) (run `burnctl doctor` for details)")
        self.assertEqual(["doctor"], phantom_commands(shipped))
        self.assertEqual(["doctor"], phantom_commands("Run 'burnctl doctor'"))
        self.assertEqual(["nope"], phantom_commands("python3 cli.py nope"))

    def test_the_matcher_leaves_real_commands_and_prose_alone(self):
        for ok in ("run `burnctl scan --reprocess`", "Run 'burnctl fix apply 3'",
                   "python3 cli.py show-other", "burnctl must be installed",
                   "burnctl updated itself", "`burnctl --help`",
                   "Run burnctl from the same machine"):
            with self.subTest(ok=ok):
                self.assertEqual([], phantom_commands(ok))


if __name__ == "__main__":
    unittest.main()

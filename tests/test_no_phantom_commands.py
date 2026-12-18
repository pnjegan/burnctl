"""No shipped text tells a user to run a command that does not exist.

THE DEFECT. Every scan that met an oversized transcript line ended with

    [scanner] Skipped oversized content in N Claude Code file(s)
    (run `burnctl doctor` for details)

and there is no `doctor` command: `burnctl doctor` prints "Unknown command".
The one place a user was pointed for an explanation was a dead end.

THE GUARD. Every file package.json ships is read, and each place it spells a
burnctl invocation the way a user would type it must name a command that
cli.COMMANDS dispatches -- both words of it, for the two-word commands
(`fix apply`, `admin prune-scan-state`). These spellings count:

    `burnctl <word>`              backticked, or inside <code>
    run 'burnctl <word>'          quoted, after run/try/see/use
    Run: burnctl <word>           after a marker and a colon (Run:, Try:,
                                  Then run:, Test with:, Usage:)
    python3 cli.py <word>         the from-a-checkout form; `python` too
    burnctl <word>   at the start of a line in a non-Python file, when the
                     line is shaped like a command and not a sentence -- how
                     README code blocks and the launcher's help spell it

WHAT IT DOES NOT CHECK, stated so nobody takes it for more than it is:
  * an instruction with no quoting and no colon ("Run burnctl doctor" in
    running prose) -- "Run burnctl from the same machine" is real prose in
    why_limit.py and has the same shape;
  * a command word built at run time (an f-string placeholder);
  * flags and arguments -- `burnctl scan --nope` passes;
  * scripts that are not burnctl commands (a README telling users to run a
    tools/ script is outside this guard).
The independent review of the first version found every one of these, and that
the first version also accepted `burnctl version` and `burnctl fix nope`.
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

_WORD = r" ([a-z][a-z0-9-]*)(?: ([a-z][a-z0-9-]*))?"
_INVOCATION = re.compile(
    r"(?:(?:`|<code>)(?:npx )?burnctl"
    r"|\b(?:[Rr]un|[Tt]ry|[Ss]ee|[Uu]se)(?: with)? ['\"](?:npx )?burnctl"
    r"|\b(?:[Rr]un|[Tt]ry|[Ww]ith|[Uu]sage):\s+(?:npx )?burnctl"
    r"|\bpython3? cli\.py)" + _WORD)
# A line that IS a command, in a file that is not Python source: the command
# must be followed by the end of the line, a comment, a flag, an argument
# placeholder or a column gap -- which "burnctl is under active development"
# is not.
_LINE_START = re.compile(r"^\s*(?:\$ )?(?:npx )?burnctl" + _WORD
                         + r"(?=\s*$|\s+[#\[<\d-]|\s{2,})")

# `help` is not in cli.COMMANDS: cli.py's main() answers it before dispatch.
# `version` is NOT here -- only the flags --version/-v exist.
_HANDLED_OUTSIDE_THE_TABLE = {"help"}


def _is_command(first, second):
    """True when `burnctl first [second]` reaches a handler."""
    if first in _HANDLED_OUTSIDE_THE_TABLE or first in cli.COMMANDS:
        return True
    return bool(second) and f"{first} {second}" in cli.COMMANDS


def phantom_commands(text, line_start=False):
    """Commands `text` tells a user to run that do not dispatch.

    `line_start` also treats a line that begins with `burnctl` as an
    invocation; it is off for Python string constants, where a sentence may
    begin with the product's name.
    """
    found = list(_INVOCATION.finditer(text))
    if line_start:
        found += [m for m in map(_LINE_START.match, text.splitlines()) if m]
    out = []
    for m in found:
        first, second = m.group(1), m.group(2)
        if not _is_command(first, second):
            name = first if first in {n.split()[0] for n in cli.COMMANDS} \
                and not second else " ".join(filter(None, (first, second)))
            if name not in out:
                out.append(name)
    return out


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
                for word in phantom_commands(
                        text, line_start=not path.endswith(".py")):
                    bad.append(f"{os.path.relpath(path, REPO)}:{line}: "
                               f"`burnctl {word}` is not a command")
        self.assertEqual([], bad, "\n" + "\n".join(bad))

    def test_the_matcher_catches_the_sentence_that_shipped(self):
        shipped = ("Claude Code file(s) (run `burnctl doctor` for details)")
        self.assertEqual(["doctor"], phantom_commands(shipped))
        for bad, want in (
                ("Run 'burnctl doctor'", "doctor"),
                ("see 'burnctl doctor'", "doctor"),
                ("Run: burnctl doctor", "doctor"),
                ("Then run: burnctl doctor now", "doctor now"),
                ("Test with: burnctl doctor", "doctor"),
                ("<code>burnctl doctor</code>", "doctor"),
                ("python3 cli.py nope", "nope"),
                ("python cli.py nope", "nope"),
                ("`burnctl version`", "version"),
                ("`burnctl fix nope`", "fix nope"),
                ("`burnctl admin nope`", "admin nope"),
                ("`burnctl fix`", "fix")):
            with self.subTest(bad=bad):
                self.assertEqual([want], phantom_commands(bad))

    def test_a_line_that_is_a_command_is_checked_outside_python(self):
        block = "```bash\nburnctl doctor   # details\nnpx burnctl scan\n```"
        self.assertEqual(["doctor"], phantom_commands(block, line_start=True))
        self.assertEqual([], phantom_commands(block))
        for prose in ("burnctl is under active development",
                      "burnctl looks at `/mnt/c/Users`"):
            with self.subTest(prose=prose):
                self.assertEqual([], phantom_commands(prose, line_start=True))

    def test_the_matcher_leaves_real_commands_and_prose_alone(self):
        for ok in ("run `burnctl scan --reprocess`", "Run 'burnctl fix apply 3'",
                   "`burnctl help`", "Run: burnctl admin prune-scan-state",
                   "`burnctl scan` reads new sessions",
                   "python3 cli.py show-other", "burnctl must be installed",
                   "burnctl updated itself", "`burnctl --help`",
                   "Run burnctl from the same machine"):
            with self.subTest(ok=ok):
                self.assertEqual([], phantom_commands(ok))


if __name__ == "__main__":
    unittest.main()

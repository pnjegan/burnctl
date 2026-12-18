"""No shipped text tells a user to run a command that does not exist.

THE DEFECTS. Every scan that met an oversized transcript line ended with

    [scanner] Skipped oversized content in N Claude Code file(s)
    (run `burnctl doctor` for details)

and there is no `doctor` command. `work-timeline` likewise told users to run
`burnctl sync-daemon --start`, which does not exist either. In both, the one
place a user was pointed for the next step was a dead end.

THE GUARD is default-deny. Every file package.json ships is read, and EVERY
place the text says `burnctl <word>` or `cli.py <word>` -- quoted or not, in
a sentence or on its own line, in a string, a docstring, a help listing or a
README -- must satisfy one of:

  * <word> is a command cli.py dispatches (for the two-word commands,
    `fix apply` and the like, the second word is checked too); or
  * <word> is listed in _PROSE below: a word that follows the product's name
    in a sentence ("burnctl reads ...", "burnctl database").

Two earlier versions of this test matched invocations by their surroundings
(backticks, "Run:", code blocks). Independent review broke both: each missed a
spelling that shipped files really use, and the second missed `sync-daemon`.
Asking the opposite question -- what is this word, if not a command? -- has no
spelling to miss.

WHAT IT STILL CANNOT SEE, stated so nobody takes it for more:
  * a phantom whose name is a word in _PROSE: "run burnctl status" would
    pass, because `burnctl status` is also a heading the statusline prints.
    Adding a word to _PROSE is therefore a decision, not a formality;
  * a command word built at run time (an f-string placeholder);
  * flags and arguments -- `burnctl scan --nope` passes;
  * scripts that are not burnctl commands (a README telling users to run a
    tools/ script is outside this guard).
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

_MENTION = re.compile(
    r"\b(?:burnctl|cli\.py) ([A-Za-z][A-Za-z0-9-]*)(?: ([a-z][a-z0-9-]*))?")

# `help` is not in cli.COMMANDS: cli.py answers it before dispatch.
# `version` is NOT here -- only the flags --version/-v exist.
_HANDLED_OUTSIDE_THE_TABLE = {"help"}

# Words that follow "burnctl" or "cli.py" in shipped prose, headings and
# docstrings. Exact, case-sensitive. None of them is a command, and none may
# be used as one in an instruction (see the docstring).
_PROSE = frozenset("""
    DB Found PostToolUse SQLite Setup already browser cannot captures charged
    command configuration could crashed data database deliberately dir
    dispatches drift find for from has have hook installed instance
    intelligence is looks must no on one overstates peak pm2 post-session
    pricing process proves publish reads running ships shows snapshots status
    stopped to trend updated uses v v2-F4 while will without
""".split())


def _two_word_prefixes():
    return {n.split()[0] for n in cli.COMMANDS if " " in n}


def phantom_commands(text):
    """What `text` says after "burnctl"/"cli.py" that is neither a command
    nor a known prose word. Each distinct offender once, in order."""
    prefixes = _two_word_prefixes()
    out = []
    for m in _MENTION.finditer(text):
        first, second = m.group(1), m.group(2)
        if first in _PROSE or first in _HANDLED_OUTSIDE_THE_TABLE:
            continue
        word = first.lower()            # cli.py lowercases the command word
        if word in cli.COMMANDS:
            continue
        if word in prefixes:
            # `burnctl fix` alone prints usage; `burnctl fix <n>` is how the
            # docs spell an argument. Only a second WORD has to be real.
            if not second or f"{word} {second}" in cli.COMMANDS:
                continue
            name = f"{first} {second}"
        else:
            name = first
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
    """(line, text) for the text of `path`: the string constants of a Python
    file (docstrings included), every line of anything else."""
    with open(path, errors="replace") as fh:
        src = fh.read()
    if path.endswith(".py"):
        return [(n.lineno, n.value) for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Constant) and isinstance(n.value, str)]
    return list(enumerate(src.splitlines(), 1))


class NoPhantomCommands(unittest.TestCase):

    def test_shipped_files_name_only_commands_that_exist(self):
        files = _shipped_files()
        for must in ("scanner.py", "work_timeline.py", "README.md",
                     os.path.join("bin", "burnctl.js")):
            self.assertIn(os.path.join(REPO, must), files,
                          f"the walk must cover {must}")
        bad = []
        for path in files:
            for line, text in _texts(path):
                for word in phantom_commands(text):
                    bad.append(f"{os.path.relpath(path, REPO)}:{line}: "
                               f"`burnctl {word}` is not a command "
                               "(or add the word to _PROSE if it is prose)")
        self.assertEqual([], bad, "\n" + "\n".join(bad))

    def test_it_catches_the_sentences_that_shipped(self):
        self.assertEqual(["doctor"], phantom_commands(
            "Claude Code file(s) (run `burnctl doctor` for details)"))
        self.assertEqual(["sync-daemon"], phantom_commands(
            "the claude.ai browser session:\n  burnctl sync-daemon --start"))

    def test_every_spelling_of_an_invocation_is_caught(self):
        for bad, want in (
                ("Run burnctl doctor for details", "doctor"),
                ("Run 'burnctl doctor'", "doctor"),
                ("Run: burnctl doctor", "doctor"),
                ("consider running: burnctl doctor", "doctor"),
                ("<code>burnctl doctor</code>", "doctor"),
                ("<code class=\"x\">npx burnctl doctor</code>", "doctor"),
                ("console.log('  burnctl doctor     Diagnose');", "doctor"),
                ("burnctl doctor → shows problems", "doctor"),
                ("burnctl annotate \"my note\"", "annotate"),
                ("- burnctl doctor   diagnose", "doctor"),
                ("`burnctl Doctor`", "Doctor"),
                ("python3 cli.py nope", "nope"),
                ("run `cli.py nope`", "nope"),
                ("`burnctl version`", "version"),
                ("`burnctl fix nope`", "fix nope"),
                ("`burnctl admin nope`", "admin nope")):
            with self.subTest(bad=bad):
                self.assertEqual([want], phantom_commands(bad))

    def test_real_commands_and_listed_prose_pass(self):
        for ok in ("run `burnctl scan --reprocess`", "Run 'burnctl fix apply 3'",
                   "`burnctl help`", "Run: burnctl admin prune-scan-state",
                   "`burnctl fix` prints usage", "burnctl fix <n>",
                   "burnctl fix 3", "`burnctl --help`", "burnctl Scan",
                   "burnctl must be installed", "burnctl reads the JSONL files",
                   "Run burnctl from the same machine"):
            with self.subTest(ok=ok):
                self.assertEqual([], phantom_commands(ok))

    def test_no_prose_word_is_a_command(self):
        """A command added later under a name already in _PROSE would be
        silently exempt; this keeps the two sets apart."""
        firsts = {n.split()[0] for n in cli.COMMANDS}
        self.assertEqual(set(), {w for w in _PROSE if w.lower() in firsts})


if __name__ == "__main__":
    unittest.main()

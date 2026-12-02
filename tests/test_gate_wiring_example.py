"""Guard for the tracked hook wiring example (docs/claude-settings.example.json).

The two mechanical gates in this repo -- the STATE-3 write gate
(tools/hooks/state_gate.py, PreToolUse Write|Edit) and the invariants hook
(tools/hooks/check_invariants.py, Stop) -- are activated by
``.claude/settings.json``, which is gitignored. So the real wiring exists in
one working copy and in no clone, and the test that checks it,
``test_state_gate_contract.py::test_6_no_regression_to_existing_hooks``,
*skips* when that file is absent. A skip reads as green. On a fresh clone, with
neither gate wired, that is precisely backwards.

This suite is the compensating control. It needs no local file, so it runs
everywhere, and it fails if the tracked example stops wiring either hook or
starts pointing at a script that no longer exists. It does NOT claim the gates
are active on this machine -- only that a clone has a correct, current recipe
to make them active, and that copying it over satisfies what the contract test
asserts.

Deliberately not asserted: that ``.claude/settings.json`` exists. Requiring it
would make the suite red for anyone who merely checked the repo out, which is
the reason the contract test skips in the first place.

Stdlib only; unittest (matches the repo's other suites).
"""
import json
import os
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(REPO, "docs", "claude-settings.example.json")
NOTE = os.path.join(REPO, "docs", "GATE-WIRING.md")

# The two gates, as (settings event, script filename). Both must be wired.
STATE_GATE = ("PreToolUse", "state_gate.py")
INVARIANTS = ("Stop", "check_invariants.py")
# The matcher the state gate must carry: PreToolUse fires per tool, so an entry
# with the wrong matcher is wired to nothing that matters.
WRITE_MATCHER_TOKENS = ("Write", "Edit")


def _load():
    with open(EXAMPLE) as fh:
        return json.load(fh)


def _commands(settings, event):
    """Every hook command string wired to ``event``, with its entry's matcher."""
    out = []
    for entry in settings.get("hooks", {}).get(event, []):
        matcher = entry.get("matcher", "")
        for hook in entry.get("hooks", []):
            out.append((matcher, hook.get("command", "")))
    return out


class TestExampleExists(unittest.TestCase):

    def test_example_is_tracked_and_valid_json(self):
        self.assertTrue(
            os.path.isfile(EXAMPLE),
            f"{EXAMPLE} is missing -- the hook wiring is gitignored, so this "
            "example is the only copy a clone can see")
        _load()   # raises on malformed JSON

    def test_install_note_exists_and_points_at_the_example(self):
        self.assertTrue(os.path.isfile(NOTE), f"{NOTE} is missing")
        with open(NOTE) as fh:
            note = fh.read()
        self.assertIn("claude-settings.example.json", note,
                      "the install note must name the file to copy")
        self.assertIn(".claude/settings.json", note,
                      "the install note must name where it is copied to")


class TestExampleWiresBothHooks(unittest.TestCase):
    """The headline: if the example stops wiring either gate, this fails."""

    def setUp(self):
        self.settings = _load()

    def test_state_gate_is_wired_on_pretooluse(self):
        event, script = STATE_GATE
        matching = [(m, c) for m, c in _commands(self.settings, event)
                    if script in c]
        self.assertTrue(
            matching,
            f"the example wires no {script} command on {event}; a clone that "
            "copies it gets NO STATE-3 write gate")

    def test_state_gate_matcher_covers_write_and_edit(self):
        """A PreToolUse entry with the wrong matcher is wired to nothing."""
        event, script = STATE_GATE
        matchers = [m for m, c in _commands(self.settings, event) if script in c]
        self.assertTrue(matchers, f"no {script} entry on {event}")
        for token in WRITE_MATCHER_TOKENS:
            with self.subTest(token=token):
                self.assertTrue(
                    any(token in m for m in matchers),
                    f"the {script} matcher(s) {matchers} do not cover "
                    f"{token!r} -- the gate would not see those writes")

    def test_invariants_hook_is_wired_on_stop(self):
        event, script = INVARIANTS
        matching = [(m, c) for m, c in _commands(self.settings, event)
                    if script in c]
        self.assertTrue(
            matching,
            f"the example wires no {script} command on {event}; a clone that "
            "copies it can mark work done with INVARIANTS.md failing")

    def test_both_gates_are_wired(self):
        """Stated as one assertion, because 'both' is the actual requirement."""
        wired = {
            script: any(script in c for _m, c in _commands(self.settings, event))
            for event, script in (STATE_GATE, INVARIANTS)
        }
        self.assertEqual(
            wired, {STATE_GATE[1]: True, INVARIANTS[1]: True},
            "the example must wire BOTH gates; a half-wired example is worse "
            "than none, because it looks installed")


class TestExampleIsUsable(unittest.TestCase):

    def test_every_referenced_script_exists(self):
        """A rename in tools/hooks/ must break the example loudly, here."""
        settings = _load()
        cmds = [c for event in settings.get("hooks", {})
                for _m, c in _commands(settings, event)]
        self.assertTrue(cmds, "the example wires no commands at all")
        for cmd in cmds:
            script = next((tok for tok in cmd.split() if tok.endswith(".py")), None)
            with self.subTest(command=cmd):
                self.assertIsNotNone(script, f"no script path in {cmd!r}")
                self.assertTrue(
                    os.path.isfile(os.path.join(REPO, script)),
                    f"{script} does not exist -- the example points at a "
                    "script that was renamed or removed")

    def test_paths_are_repo_relative(self):
        """An absolute path would leak a maintainer layout and break on clone."""
        settings = _load()
        for event in settings.get("hooks", {}):
            for _m, cmd in _commands(settings, event):
                with self.subTest(command=cmd):
                    self.assertNotIn("/root/", cmd)
                    self.assertNotIn("/home/", cmd)
                    self.assertNotIn("~", cmd)

    def test_copying_the_example_satisfies_the_contract_test(self):
        """Mirrors test_state_gate_contract.py::test_6's assertions exactly.

        That test is the one that skips without a local settings file. If the
        example did not satisfy it, following the install note would turn a
        skip into a failure -- so this pins the two together without editing
        the contract test.
        """
        settings = _load()
        stop_cmds = json.dumps(settings["hooks"]["Stop"])
        self.assertIn("check_invariants.py", stop_cmds)
        pre = json.dumps(settings["hooks"].get("PreToolUse", []))
        self.assertIn("state_gate.py", pre)
        self.assertIn("Write|Edit", pre)


if __name__ == "__main__":
    unittest.main()

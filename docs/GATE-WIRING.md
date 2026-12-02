# Wiring the two gates — install note

This repo has two mechanical gates. Both are **hooks**, and a hook that is not
wired does nothing at all:

| Gate | Hook | Event | What it does |
|---|---|---|---|
| STATE-3 write gate | `tools/hooks/state_gate.py` | `PreToolUse` on `Write\|Edit` | Blocks a write inside a declared goal-run that has no human STATE-3 approval token. See [STATE-GATE.md](STATE-GATE.md). |
| Invariants | `tools/hooks/check_invariants.py` | `Stop` | Blocks "done" while an `INVARIANTS.md` check (I1/I2/I3/I5) is failing. See [../INVARIANTS.md](../INVARIANTS.md). |

They are wired in `.claude/settings.json`, which is **gitignored** — so they
survive in exactly one working copy and in no clone. That is the gap this note
and [claude-settings.example.json](claude-settings.example.json) close: the
wiring is now readable, reviewable and diffable in version control, even
though the file that activates it cannot be tracked.

## Install

From the repo root:

```
mkdir -p .claude
cp docs/claude-settings.example.json .claude/settings.json
```

If you already have a `.claude/settings.json`, **merge** rather than overwrite
— that file also holds your own permissions and any other hooks. Add the two
`hooks` entries from the example and keep the rest.

Then restart (or start) Claude Code in this directory: hooks are read at
session start, so an edit mid-session is not live.

## Check it took

```
python3 -m pytest tests/test_state_gate_contract.py -q
```

`test_6_no_regression_to_existing_hooks` is the one that reads
`.claude/settings.json`. Before you install, it **skips**; after, it runs and
asserts both hooks are wired. A skip is not a pass — see the caveat below.

For the gate itself, the red-team case is
`test_1_redteam_state3_write_without_token_blocks`, which runs either way
because it drives `state_gate.decide()` directly rather than through the
wiring.

## Caveat: a skip looks like a pass

`test_6` skips when `.claude/settings.json` is absent, which is every fresh
clone. So the contract test reports green on a clone where neither gate is
wired — the one case where you most want to be told. The skip is deliberate
(the file is gitignored; a hard failure would make the suite red for anyone
who merely checked the repo out), and `tests/test_gate_wiring_example.py` is
the compensating control: it is tracked, needs no local file, and fails if the
example stops wiring either hook.

If you would rather the contract test fail loudly on an unwired checkout, it
is a one-line change in `tests/test_state_gate_contract.py` — replace the
`self.skipTest(...)` call in `test_6_no_regression_to_existing_hooks` with:

```python
            self.fail(".claude/settings.json missing — the STATE gate and the invariants hook are NOT wired; see docs/GATE-WIRING.md")
```

That is a deliberate policy change, not a cleanup: it makes an unconfigured
clone a red suite. Decide it on purpose.

## What the example deliberately does not wire

- `tools/hooks/prevent_repeated_reads.py` — an efficiency hook, not a gate.
  Nothing in the contract depends on it.
- `hooks/pre_tool_use.sh` / `hooks/post_tool_use.sh` — the **product's** live
  cost-meter hooks, for a burnctl *user's* `~/.claude/settings.json`. Those are
  documented in [HOOKS_SETUP.md](HOOKS_SETUP.md) and are a different thing from
  these two repo gates.

## What wiring does not buy you

From [STATE-GATE.md](STATE-GATE.md), restated because it is easy to forget once
a gate is installed: this is not a security boundary. The gate does not match
`Bash`, so a shell redirect goes around it, and an agent with shell access can
write the approval token itself. It also fails **open** outside a declared
goal-run, so forgetting to `mint` means no gate at all. What it buys is that a
bypass becomes an explicit, auditable act instead of a judgement call inside a
reasoning chain.

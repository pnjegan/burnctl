# GOAL: RULE-INVENTORY

**Target file:** `docs/goals/RULE-INVENTORY.md`
**Single concern:** Enumerate EVERY blocking rule in the repo and classify each as **GATE** (hard-stop, never auto-passed) or **FRICTION** (auto-remediable, with a known-safe remedy). Output one classified table. This is read-only discovery + one generated artifact — NO behaviour change, NO loop code, NO remediation wired yet.

This table is the foundation the autonomous loop is built on: the loop automates through FRICTION and hard-stops at every GATE. Misclassifying one GATE as FRICTION is the worst possible error — when unsure, classify as GATE.

---

## STATE 1 — read-only (no writes)
Discover and report every source of a blocking/halting rule. Do NOT assume — enumerate from the actual files:
- `INVARIANTS.md` + `tools/hooks/check_invariants.py` — every invariant (I1, I2, I3, I5, …): what each asserts, and what a failure blocks.
- `harness.sh`, `loop_runner.py` — any stop/halt/approval points.
- `CLAUDE.md`, `AGENTS.md`, `claude_agents_verifier.md` — stated rules (e.g. the Deploy Rule, STATE gates, no-push, scope-guard).
- Any stop hooks / `.claude/` settings / git hooks that can halt a run.
For each rule found, capture: id/name, source file, what it checks, what it blocks on failure.

**STOP.** Output the raw enumerated list + the files it came from. Await approval before classifying.

## STATE 2 — plan (await explicit approval)
Propose, then wait:
- The classification rubric: **GATE** = irreversible OR leaves the box OR out-of-lane OR unrecoverable OR needs human judgement (push/deploy, DB migration, credential change, scope violation, unapproved criteria). **FRICTION** = reversible AND has a deterministic known-safe remedy (e.g. I3 stale daemon → `bash deploy.sh`; failing test → iterate; format fail → fix).
- For each FRICTION candidate, the EXACT remedy command and why it's safe.
- The output doc shape: a table with columns `rule | source | checks | on-fail-blocks | class | remedy (if FRICTION) | rationale`.
- Default-to-GATE rule for anything ambiguous, stated explicitly.

Await approval before writing.

## STATE 3 — write + assert (one artifact, one commit)
Write `docs/RULE-CLASSIFICATION.md` (the table). Then PROVE it — run FAILS unless:
1. **Coverage:** every rule enumerated in STATE 1 appears in the table exactly once (count match).
2. **No unclassified:** every row is exactly GATE or FRICTION — no blanks, no "maybe".
3. **FRICTION completeness:** every FRICTION row has a non-empty remedy command.
4. **GATE policy match:** push/deploy, migrations, credential changes, scope violations are ALL classified GATE (assert these specific ones are never FRICTION).
5. **Determinism:** regenerating from the same repo state yields an identical table.

**Independent verifier:** fresh-eyes pass confirms no rule was silently dropped, no GATE was softened to FRICTION, and the doc is the ONLY file written (no loop/remediation code snuck in — scope guard).

Commit only on green. **No push.**

## Run
```
claude "Execute docs/goals/RULE-INVENTORY.md. STATE 1 ONLY — read-only, no writes. Then STOP and show findings + await approval."
```
(Or via the repo's own `harness.sh` if that's the disciplined path — confirm its args first, don't guess.)

## Out of scope — later goals, do NOT touch
- Wiring any remedy (that's GOAL-FRICTION-REMEDIES)
- The loop-driver, auditor isolation, reviewer (separate goals)
- Any behaviour change to existing invariants/hooks — this goal only *describes* them

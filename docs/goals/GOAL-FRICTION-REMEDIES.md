# GOAL: FRICTION-REMEDIES (WET — first live-trigger goal)

**Target file:** `docs/goals/GOAL-FRICTION-REMEDIES.md`
**Single concern:** Convert `loop_driver`'s `DRY_RUN_REMEDY` branch from log-only to **real execution — for exactly ONE remedy (A3/A8 `bash deploy.sh`), behind a hard allow-list.** A11's identical-DB-path proof is BUILT AND TESTED but stays DRY-RUN (not armed). A12 is EXCLUDED entirely. Every existing safety property (caps, `pushed=False`, post-write-assert→auto-rollback, A3→A9 escalate-not-retry) must survive unchanged.

This is the first goal that pulls a live trigger. Scope is deliberately one idempotent, health-verified, reversible command.

## PREREQUISITE — hard, non-negotiable
**The working tree MUST be clean before any wet run.** `loop_runner`'s rollback is `git reset --hard HEAD~1`, which DISCARDS uncommitted changes to tracked files. Wet-running with a dirty tree risks destroying uncommitted work. This is enforced as a preflight assertion below, not left to memory.

## STATE 1 — read-only
(Largely done — re-confirm and report:)
- The exact `DRY_RUN_REMEDY` branch in `loop_driver.py` and what minimal change arms it.
- `deploy.sh`'s real exit-code contract (0 = restarted+health-verified; 1 = version mismatch → A9).
- The A11 resolver targets + how a resolved DB path can be captured pre/post for the equality proof.
- Confirm A12's occurrence profile (output vs backup-resolver/regex/env) — record as evidence for a separate reclassification amendment. **Do NOT touch A12 code.**

**STOP.** Report + await approval.

## STATE 2 — plan (await approval)
Propose, then wait:
- **Allow-list:** an explicit set of rule-ids permitted to execute wet — initially `{A3, A8}` ONLY. Any FRICTION remedy NOT on the list falls back to dry-run log + escalate. Default-deny; adding to the list is a human decision.
- **Wet execution:** run the remedy via subprocess, capture exit code/stdout. Exit 0 → re-run (next outer iteration). **Non-zero → escalate per `escalates_to` (A3→A9), zero retries.**
- **Preflight guard:** driver refuses to start a WET run if `git status --porcelain` is non-empty → STOP + escalate "dirty tree".
- **A11 proof (built, not armed):** implement `resolved_db_path()` capture + pre/post equality assert, and test it — but A11 stays OFF the allow-list. Arming it is a later goal.
- **Wet budget caps:** caps now gate real work; the machine-wide probe over-counts (documented known limitation) → recommend a conservative explicit cap and surface `budget.attribution` in every escalation record.
- Wet mode must be **opt-in explicit** (e.g. `wet=True` / `--wet`), never the default.

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Run FAILS unless:
1. **Preflight:** dirty tree + wet mode → STOPs before executing anything, escalates "dirty tree". (Proves the rollback data-loss guard.)
2. **Allow-list default-deny:** a FRICTION rule NOT on the allow-list (use A11) → never executes; dry-run logged + escalated. Assert no subprocess ran.
3. **A3 wet success:** allow-listed remedy with a mocked exit-0 command → executes, re-runs, continues.
4. **A3 wet failure → A9:** mocked exit-1 → ESCALATES to A9, **zero retries**, no second execution.
5. **A11 proof correctness:** pre/post resolved-path equality assert catches a changed path (fixture) — while A11 remains dry-run/unarmed.
6. **A12 untouched:** assert no code path can execute an A12 remedy.
7. **Invariants survive:** `pushed==False` on every branch; caps still bind; dry-run remains the DEFAULT (wet is opt-in).
8. **Determinism:** routing decisions unchanged for same inputs.

Tests use **mocked commands** for wet paths — the suite must NOT actually restart pm2 or deploy. One manual, human-observed real `deploy.sh` run may be recorded in the ledger separately.

**Independent verifier:** fresh context confirms — allow-list is default-deny, A11/A12 cannot execute, dirty-tree preflight unbypassable, no push path, dry-run still default, scope-guarded.

Commit on green. **NO push.**

## Out of scope — later goals
- Arming A11 wet (separate goal, after its proof is trusted)
- A12 in any form (recommend reclassifying A12 → GATE via a separate amendment)
- Per-loop cost attribution (shared with the agent-eval track — build once)
- Unattended wet running with no human present (only after several observed wet runs)

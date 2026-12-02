# GOAL: LOOP-DRIVER

**Target file:** `docs/goals/LOOP-DRIVER.md`
**Single concern:** Build the autonomous LOOP-DRIVER that drives a goal to green — routing each blocking failure by its class in `docs/RULE-CLASSIFICATION.md`, auto-remediating FRICTION, iterating on agent-judgement GATEs, and HARD-STOPPING on human GATEs — under hard budget caps + a stall detector. **EXTENDS** existing `loop_runner.py`; does NOT rebuild it. Remedy execution is **DRY-RUN** for this goal (real wet-run wiring = later GOAL-FRICTION-REMEDIES). **NO push, ever.**

The headline property: given an UNREACHABLE goal, the driver STOPS at the cap and escalates — never loops forever, never burns past budget. That test is the reason this goal exists.

## STATE 1 — read-only
Discover, report, don't assume:
- `loop_runner.py`: existing brakes (abort_ceiling=3, the 6 axes, post-write auto-rollback, no-autonomous-push, accept-out human gate) and its public entry points — what it already does vs what the driver must add.
- `docs/RULE-CLASSIFICATION.md`: the schema (class + resolves_by + remedy) the driver reads to route.
- How iterations/tokens are counted today, if at all (for budget caps).
- Where a goal's assertions live + how pass/fail is read.

**STOP.** Report the loop_runner surface + the exact seams the driver hooks into. Await approval.

## STATE 2 — plan (await approval)
Propose, then wait:
- **Router:** on a blocking failure, look up the rule → **FRICTION**: run remedy (DRY-RUN — log it, don't execute) then re-run; if the remedy maps to a GATE (A3→A9), **ESCALATE not retry**. **GATE resolves_by=loop-iteration**: feed failure reason back, iterate. **GATE resolves_by=human**: STOP + escalate.
- **Governance:** hard caps `max_iterations`, `max_tokens`, `max_usd` (all required — no default-infinite); STALL = no assertion-count progress in N iters → STOP+escalate. Any cap breach → STOP+escalate, never continue.
- **DONE** = all goal assertions green AND auditor pass AND reviewer approve AND invariants pass. Nothing softer.
- Reuse loop_runner's abort_ceiling + rollback; the driver adds router + caps + stall ON TOP, does not replace them.
- **Escalation output:** a structured "why I stopped" record (rule/cap/stall + last state) for the human.

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Implement (remedy execution DRY-RUN only). Run FAILS unless:
1. **IMPOSSIBLE-GOAL:** unreachable goal → stops at max_iterations (or budget), escalates, `pushed==False`, iters ≤ cap. Proves no infinite loop.
2. **BUDGET:** token/usd cap breach mid-run → STOP+escalate, not continue.
3. **STALL:** assertions flat N iters (still under iteration cap) → STOP+escalate.
4. **ROUTING-friction:** FRICTION failure → remedy invoked (dry-run logged) then re-run attempted.
5. **ROUTING-human:** human-GATE failure → immediate STOP+escalate, zero retries.
6. **ROUTING-judgement:** agent-judgement GATE fail → feeds back + iterates (bounded by abort_ceiling).
7. **ESCALATE-ON-GATE-REMEDY:** a FRICTION remedy mapping to a GATE (A3→A9) → escalates, not retried.
8. **NO-PUSH:** no code path pushes; `pushed` stays False across every branch.
9. **Determinism:** same mocked inputs → same decisions.

Tests use MOCK goals + a MOCK rule table — no real remedy runs, no real deploy, no network.

**Independent verifier:** fresh context confirms caps are unbypassable, human-GATEs never auto-pass, no real remedy executed, driver is the only new surface (scope guard), no push path exists.

Commit on green. **NO push.**

## Run
```
claude "Execute docs/goals/LOOP-DRIVER.md. STATE 1 ONLY — read-only. Then STOP + await approval."
```

## Out of scope — later goals, do NOT touch
- Wiring REAL friction remedies / wet-run execution (GOAL-FRICTION-REMEDIES — incl. the A11 identical-DB-path proof)
- Auditor + reviewer as separate fresh-context agents
- Any unattended WET run — enabled only after remedies are validated

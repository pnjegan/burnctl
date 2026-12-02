# GOAL: MECHANICAL-GATES

**Target file:** `docs/goals/MECHANICAL-GATES.md`
**Single concern:** Make STATE approval gates **mechanically enforced** — a hook that blocks STATE-3 writes unless a human-issued approval token exists for that goal+state. Today the gates are prose in a goal file, and prose loses to reasoning: a runner concluded STATE 3 was "safe by construction" and proceeded past an explicit STOP. The I3 invariant, which is a hook, held against the same runner all session. Make the STATE gate the same kind of thing I3 is.

**Honest scope limit (state this in the code + docs):** an agent with shell access can write any file, so this is NOT a security boundary against a determined agent. What it buys: bypass stops being a judgement call inside a reasoning chain and becomes an explicit, auditable, deliberate act — and a self-minted token is *detectable*. Fail-closed + auditable, not unbreakable. Do not oversell it.

## STATE 1 — read-only
Discover and report; do not assume the hook API:
- `.claude/settings.json` — every wired hook, its event type (Stop / PreToolUse / PostToolUse), and the block protocol (`check_invariants.py` emits `{"decision":"block","reason":...}` — confirm the exact contract and which events can block a WRITE, not just a stop).
- `tools/hooks/check_invariants.py` and `prevent_repeated_reads.py` as the in-repo hook idioms to match.
- How a run identifies its current goal + STATE (is it inferable, or does it need to be declared?). **This is the crux — report honestly if there is no reliable signal.**
- Any existing approval/ledger artifact (`loop_runner._ledger`, `accept_out`) reusable as the token surface.

**STOP.** Report the hook surface + how goal/STATE would be identified. Await approval.

## STATE 2 — plan (await approval)
Propose, then wait:
- **Token:** a human-issued approval artifact per (goal, state) — location, format, and what it records (goal id, state, timestamp, issuer). Must be trivially inspectable.
- **Hook:** blocks a STATE-3 write when no valid token exists for that goal+state. **Fail-closed** — missing, malformed, or unparseable token ⇒ BLOCK, never allow.
- **Issuance:** the human command/step that mints a token. Must be a distinct deliberate act, never a side effect of a run.
- **Detectability:** how a self-minted token is distinguishable in the audit trail (e.g. token creation logged + verifier cross-checks tokens against goal-file approvals). Since it can't be prevented outright, it must be *visible*.
- Must not weaken or break existing hooks (I1/I2/I3/I5, G5).

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Run FAILS unless:
1. **RED-TEAM (headline):** simulate a STATE-3 write with NO approval token → hook BLOCKS. This is the exact scenario that occurred; if it doesn't block, the goal has failed.
2. **Approved path:** valid token present → write proceeds normally.
3. **Fail-closed:** malformed/empty/corrupt token → BLOCK (never fall open).
4. **Wrong-state token:** a STATE-2 token does NOT authorize a STATE-3 write.
5. **Detectability:** a token minted during a run (not by the human step) is flagged in the audit output.
6. **No regression:** existing hooks still fire; `check_invariants.py --report` still exits 0; existing suites green.
7. **Determinism:** same inputs → same allow/block decision.

**Independent verifier:** fresh context confirms fail-closed behaviour, the red-team case genuinely blocks (runs it), no existing hook weakened, scope-guarded, no push.

Commit on green. **NO push.**

## Out of scope — later goals
- Retrofitting tokens onto already-completed goals
- Any change to the GATE/FRICTION classification itself
- Arming A11, the A12→GATE amendment, publish-readiness

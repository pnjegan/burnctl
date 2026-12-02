# GOAL: HARDEN-NONE-CONN (self-auditing, iterate-until-green)

**Target file:** `docs/goals/HARDEN-NONE-CONN.md`
**Single concern:** No burnctl command may traceback on a fresh install. Build a **command-enumeration harness** that runs EVERY CLI command in an isolated fresh environment and reports which ones crash — then fix until that harness is fully green. `FIX-FRESH-BRIEF` fixed `brief`; the audit found ~20 other unguarded `get_conn()` sites, so BLOCKER-1 was one symptom of a class. NO push, NO publish.

**This goal is a loop, not a one-shot.** Success is objective and machine-checked: *the enumeration harness reports zero crashing commands*. Iterate — audit → fix → verify → re-audit — until that holds. A partial fix is not done. If a fix regresses something else, iterate again.

## Why enumeration, not grep
Grep finds `get_conn()` call sites. It does NOT find the user-visible crashes those sites cause, and it misses fresh-install failures with other causes (missing dirs, absent config, empty tables, unwritable paths). **The harness must drive off observed behaviour, not a static list** — run the commands, see what breaks. The "~20 sites" figure is a hint, not the scope.

## STATE 1 — read-only audit (no writes)
- **Enumerate every command** from the `commands` dict in `cli.py` (plus the two-word forms like `fix`/`admin`) — derived from the code, not hand-listed.
- **Run each** in a genuinely isolated fresh env (temp HOME, no DB, no `~/.burnctl`, no `~/.claude` logs, no pm2) and record for each: exit code, whether it tracebacked, and the failure's root cause.
- Report the **empirical failure list** — this, not the grep count, is the scope.
- Report whether each failure is the `None`-conn class or a different fresh-install cause.
- Report the fix-shape options with evidence: **per-site guards** vs **one boundary fix** (e.g. making `get_conn()`/its callers fail cleanly once). State which is safe here and why — the boundary fix is smaller and can't be forgotten on the next new command, but is broader; STATE 1 decides from the code, not from preference.
- Confirm the `FIX-FRESH-BRIEF` idiom to reuse (`None` = no data → friendly, exit 0; raise = unusable → error naming the path, exit 1). **Do not invent a second pattern.**

**STOP.** Report the empirical failure list + the fix-shape recommendation. Await approval.

## STATE 2 — plan (await approval)
- The chosen fix shape, justified from STATE 1's evidence.
- How each failing command distinguishes **no data** (friendly, exit 0) from **broken/unusable** (clear error naming the path, exit 1) — the FIX-FRESH-BRIEF rule, applied uniformly. "No data yet" must never mask a real failure.
- Commands where "no data" is not a sensible outcome (if any) and what they should do instead.
- **The harness becomes a permanent test** that auto-discovers commands from the `commands` dict, so a future command that crashes on fresh install FAILS THE SUITE automatically. It must not be a hand-maintained list that silently misses command #21.
- The iteration protocol: after each fix pass, re-run the full harness + full suite; continue until zero failures and zero regressions.

Await approval.

## STATE 3 — write + assert (iterate until green)
Run FAILS unless:
1. **HEADLINE — zero crashes:** the enumeration harness runs every discovered command in a fresh isolated env; **none tracebacks**; each exits 0 with a useful message or non-zero with a clear error. No exceptions, no xfails, no skips.
2. **Auto-discovery:** the harness derives its command list from `cli.py`'s `commands` dict at runtime — assert that adding a command to that dict adds it to the harness automatically (test with a stub).
3. **No masking:** for each fixed command, an unusable/corrupt DB produces a clear error naming the path and a non-zero exit — NOT the "no data" message.
4. **No regression with data:** with a populated DB, every command's output is unchanged (byte-identical where deterministic; otherwise structurally equivalent with the diff shown).
5. **Single idiom:** the FIX-FRESH-BRIEF pattern is reused, not duplicated or forked — assert one detection pattern across the codebase.
6. **Isolation:** the harness never touches the real DB, real `~/.burnctl`, or the running pm2 daemon — assert the real DB is byte-identical before/after.
7. **Determinism:** same inputs → same outputs and exit codes.
8. **Full suite green:** the entire existing suite passes; no test weakened, deleted, or marked xfail to achieve green.

**Iterate:** if any assertion fails, fix and re-run the whole harness — do not mark done on a partial pass. Bounded by the existing abort_ceiling; on repeated failure, STOP and escalate with the remaining failure list rather than declaring success.

**Independent verifier:** fresh context re-runs the harness in its own isolation, confirms zero tracebacks, confirms no test was weakened or skipped to manufacture green, confirms the no-data/unusable distinction holds per command, confirms populated-DB behaviour unchanged, scope-guarded, no push.

Commit on green. **NO push** — verify against the REMOTE (`git ls-remote`), not `git status`. **NO npm publish.**

## Out of scope
- **BLOCKER-3 (`/root/backups/claudash`) — DO NOT FIX.** Gated behind SEC-001: `set_setting` still writes plaintext, so a working backup would replicate plaintext secrets.
- BLOCKER-2 (root-owned DB path) and BLOCKER-4 (shipped maintainer project names) — separate goals; BLOCKER-4 needs a human decision.
- Any feature work, refactor, or unrelated cleanup noticed along the way — report, don't touch.

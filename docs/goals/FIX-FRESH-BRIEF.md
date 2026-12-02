# GOAL: FIX-FRESH-BRIEF

**Target file:** `docs/goals/FIX-FRESH-BRIEF.md`
**Single concern:** Fix **BLOCKER-1** from `docs/PUBLISH-READINESS.md` — `burnctl brief` tracebacks on a fresh install because `get_conn()` returns `None` and is passed straight into `compute_daily_snapshots` (`cli.py:2213-2215`). Make it exit cleanly with a graceful "no data yet" message. Success is objective: the existing smoke-test `expectedFailure` flips to a real pass. NO push, NO publish.

**Why first:** it is the smallest of the four blockers and it fixes the single worst moment a public CLI can have — someone installs it, runs it before any data exists, sees a stack trace, and uninstalls.

## The trap this goal must avoid (read before planning)
A bare `if conn is None: print("no data yet")` would also swallow **real** failures — a corrupt DB, a permissions error, a half-written file — and tell the user "no data yet" when something is actually wrong. That is worse than the traceback, because it is silent. **"No data yet" must mean genuinely no data, not "something went wrong and I stopped looking."** Distinguish the cases.

## STATE 1 — read-only
Discover, report, don't assume:
- `db.get_conn()` / `db.resolved_db_path()` — under exactly which conditions does `get_conn()` return `None`? Enumerate them (file absent? unreadable? malformed? exception swallowed?). Report what it does NOT distinguish.
- `cli.py:2213-2215` and every other `cmd_*` that passes a possibly-`None` conn onward — is `brief` the only one, or does the same latent bug exist elsewhere? Report all sites; **fixing the others is out of scope** unless trivially identical (flag for a follow-on).
- How `--calibrate` and the statusline already handle no-DB gracefully — reuse their idiom, don't invent a new one.
- The exact smoke-test `expectedFailure` in `tests/test_publish_smoke.py` that must flip green.

**STOP.** Report the `None` conditions + the idiom to reuse. Await approval.

## STATE 2 — plan (await approval)
Propose, then wait:
- The guard, and how it **distinguishes "no DB / no data" (friendly message, exit 0) from "DB present but unusable" (clear error naming the path and the reason, non-zero exit)**. State each case explicitly.
- The exact user-facing copy for the empty case — it should tell a new user what to do next (e.g. that data appears once sessions have been scanned), not just report emptiness.
- Confirm the fix reuses the existing no-DB idiom from `--calibrate`/statusline rather than adding a second pattern.
- Confirm no behaviour change when a DB **does** exist.

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Run FAILS unless:
1. **HEADLINE:** the `expectedFailure` in `tests/test_publish_smoke.py` flips to a genuine pass — `burnctl brief` in an isolated fresh env (temp HOME, no DB, no history) exits **0** with the friendly message and no traceback. Remove the `xfail` marker; it must pass as a normal test.
2. **Unusable-DB case:** a DB path that exists but is unreadable/corrupt produces a **clear error naming the path**, non-zero exit — NOT the "no data yet" message.
3. **No regression with data:** with a populated DB, `brief` output is byte-identical to before the fix.
4. **Isolation:** tests do not touch the real DB or `~/.burnctl` — assert the real DB is byte-identical before/after.
5. **Single idiom:** the guard reuses the existing no-DB pattern; assert no duplicate/competing handling was introduced.
6. **Determinism:** same inputs → same output and exit code.

**Independent verifier:** fresh context confirms the smoke test genuinely passes (re-runs it in isolation), the unusable-DB case is distinguished from the empty case, populated-DB output is unchanged, scope-guarded to the guard + tests, no push.

Commit on green. **NO push** — verify against the REMOTE (`git ls-remote`), not `git status`. **NO npm publish.**

## Out of scope
- BLOCKER-2 (root-owned DB path), BLOCKER-4 (shipped maintainer project names) — separate goals
- **BLOCKER-3 (`/root/backups/claudash`) — DO NOT FIX.** Gated behind SEC-001: `set_setting` still writes plaintext, so making backups work would replicate plaintext secrets.
- The same `None`-conn bug in other commands (report in STATE 1, fix in a follow-on)

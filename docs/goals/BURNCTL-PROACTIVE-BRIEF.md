# GOAL: BURNCTL-PROACTIVE-BRIEF

**Target file:** `docs/goals/BURNCTL-PROACTIVE-BRIEF.md`
**Single concern:** Add a `burnctl brief` command that produces a proactive, cross-day, per-project usage brief with baseline-anomaly flagging. Deterministic and fixture-testable. NO live daemon (separate goal). NO data-source migration (consume the existing parsed model behind an interface seam).

This is the minimum feature that makes burnctl *proactive* (comes to you) instead of a dashboard you check. Everything else in the roadmap is reactive; this is the differentiation.

---

## STATE 1 — read-only (no writes)
Discover and report. Do NOT assume paths — no fabrication.
- Locate the existing usage parser / data model (what the ccusage-style JSONL parse already populates). Report its module path, the record shape (timestamp, project, model, input/output/cache tokens, cost), and how per-session / per-day aggregation currently works.
- Locate the CLI subcommand registration pattern (how the statusline / dashboard commands are wired).
- Locate the test runner + any existing fixtures.
- Report where multi-account is handled, so brief can be account-scoped.

**STOP.** Output findings + the exact files you will touch. Await approval.

## STATE 2 — plan (await explicit approval)
Propose, then wait:
- A `UsageSource` interface (one method: return normalized usage records for a date range) with ONE adapter wrapping the current parser. Build the SEAM for a future hook/OTEL source — not the migration.
- `brief(range_days, account) -> Brief` **pure** function: group by project; per project compute total tokens, cost, cache-hit %, and a baseline = rolling mean over prior days in range; flag anomaly when today's project burn > mean + k·stddev (default k=2; require ≥3 prior days or skip the flag). **NO ML.**
- Attribution: for each flagged project, surface the top contributing cause from the records (e.g. cache-miss spike, model-mix shift). Heuristic — and labelled as heuristic.
- `burnctl brief [--days N] [--account X] [--json]`: human table by default; `--json` for machine output.

Await approval before writing.

## STATE 3 — write + assert (one concern, one commit)
Implement, then PROVE it. The run FAILS unless every assertion passes:
1. **Unit:** fixture with a known 3× spike on day N for project P → brief flags exactly P, leaves steady projects unflagged, baseline math matches a hand-checked case.
2. **Unit:** <3 prior days of data → no false anomaly flag.
3. **Unit:** `--json` emits valid, parseable JSON: per project `{tokens, cost, cache_pct, baseline, anomaly:bool, cause?}`.
4. **Integration:** `burnctl brief --days 7` runs on real local data, exits 0, prints ≥1 project.
5. **Determinism:** identical input twice → byte-identical output.

**Independent verifier:** run the assert suite in a clean subshell; a second reviewer pass confirms (a) no network calls, (b) no writes outside the brief module + its tests, (c) NO live-daemon or data-source-migration code snuck in (scope guard).

Commit only after all pass. **No push without explicit approval.**

## Run
```
bash scripts/loop.sh --goal docs/goals/BURNCTL-PROACTIVE-BRIEF.md --mode semi
```

## Out of scope — later goals, do NOT touch
- `burnctl watch` live daemon (Goal 2)
- live nudges / auto-remediation (Goal 3)
- hook/OTEL data-source adapter (Goal 4 — only the interface seam is built here)

# GOAL: BRIEF-CALIBRATE

**Target file:** `docs/goals/BRIEF-CALIBRATE.md`
**Single concern:** Add a `burnctl brief --calibrate [--days N]` mode that reads EXISTING `daily_snapshots` history, computes the anomaly robust-score for every project-day retrospectively (same median+MAD math the brief uses), and reports the score distribution + a **suggested** k. It SUGGESTS ONLY — it must NOT mutate `BRIEF_MAD_K` or any config. This removes the blind k=5.0 by grounding the threshold in real data before public launch. Read-only over data + one new CLI flag. NO push.

Why now: the brief's k=5.0 was set blind. Publishing the proactive brief with an untuned threshold ships the headline feature broken — noise or silence. History already exists in daily_snapshots, so calibration needs no waiting.

## STATE 1 — read-only
Discover, report, don't assume:
- `brief.py`: the exact robust-score function (median+MAD, k, floor, ≥3-day guard) so calibrate reuses it, not a reimplementation.
- How much history `daily_snapshots` holds (date range, project-day row count) via `db.get_daily_snapshots` — enough to calibrate?
- Where `BRIEF_MAD_K` / floor / guard live, so calibrate can REPORT current-vs-suggested WITHOUT writing them.
- The `--json` plumbing in `cmd_brief` to extend cleanly.

**STOP.** Report the scoring seam + available history depth. Await approval.

## STATE 2 — plan (await approval)
Propose, then wait:
- `brief --calibrate [--days N]`: for every project-day in range, compute the robust-score using its prior-window (identical to the brief's live path — reuse the function, no fork).
- Output: distribution (p50/p90/p95/p99 of scores), and a table of "flag count / flag-rate at k ∈ {3,4,5,6,8}".
- Suggested k: the smallest k whose flag-rate lands in a stated sane band (propose: flag ~top 2–5% of project-days) — state the heuristic explicitly; it's a suggestion, not a mutation.
- `--json` emits the full distribution + suggestion machine-readably.
- Explicit: calibrate performs ZERO writes to config/DB — read-only.

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Implement. Run FAILS unless:
1. **Reuse:** calibrate calls the SAME scoring function as the live brief (assert no duplicate median/MAD logic — one source).
2. **Distribution correctness:** on a fixture with hand-checked scores, percentiles + per-k flag counts match by hand.
3. **Read-only:** calibrate mutates NO config value and writes NO DB row — assert `BRIEF_MAD_K` and DB are byte-identical before/after a run.
4. **Insufficient-history:** history below the guard → calibrate reports "insufficient to calibrate", does not emit a bogus k.
5. **Determinism:** same data → identical suggestion + distribution.

**Independent verifier:** fresh context confirms no config/DB mutation, scoring logic is reused not reimplemented, `--calibrate` is the only new surface (scope guard), no push.

Commit on green. **NO push.**

## Run
```
claude "Execute docs/goals/BRIEF-CALIBRATE.md. STATE 1 ONLY — read-only. Then STOP + await approval."
```

## Out of scope — later goals, do NOT touch
- Auto-SETTING k (human decision — calibrate only suggests)
- The watch daemon (GOAL-WATCH)
- Publish-readiness / genericization (GOAL-PUBLISH-READY)
- Any config or DB write

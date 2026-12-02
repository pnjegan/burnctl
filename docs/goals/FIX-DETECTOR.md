# GOAL: FIX-DETECTOR

**Target file:** `docs/goals/FIX-DETECTOR.md`
**Single concern:** Fix the anomaly detector so a threshold actually exists. Calibration over 310 real project-days showed k=5 flags **13.2%** and even k=8 flags **11.3%** — no k lands in the 2–5% band (p95≈20.6, p99≈116.7). Diagnose the cause, apply the minimal scoring change, and **prove the fix by re-calibration**. NO push.

**Depends on:** BRIEF-REFRAME should land first (it changes brief's *output*; this changes brief's *scoring* — sequencing them avoids a tangled diff in `brief.py`).

**Hypothesis to test, not assume:** the median/MAD baseline is polluted by idle/near-zero project-days (a solo dev touches each project rarely, so any active-work day reads as a massive outlier), and raw-difference scoring on right-skewed multiplicative cost produces the fat tail. **STATE 1 must confirm or refute this from data before any fix is designed.**

## STATE 1 — read-only diagnostic (no writes)
Produce the evidence, don't assume it:
- Per project: count of **active** days (cost ≥ `BRIEF_MIN_COST_FLOOR`) vs **idle/near-zero** days; the fraction of each project's `prior_costs` that are below floor.
- Recompute the score distribution three ways and report each: **(a)** current (unchanged), **(b)** active-day-only baseline (priors filtered to cost ≥ floor), **(c)** log-scaled cost, **(d)** both. For each: p50/p90/p95/p99 and flag-rate at k ∈ {3,4,5,6,8}.
- Report how many project-days would **lose** their baseline under an active-day-only filter (projects with <3 active prior days → "insufficient"), i.e. the coverage cost of the fix.
- Report the zero/negative-cost handling problem for log-scaling (log(0) undefined) and what candidate handles it (e.g. `log1p`, or a floor).

**STOP.** Report the four distributions + coverage cost. Await approval. **The chosen fix is decided from this data, not from the hypothesis.**

## STATE 2 — plan (await approval)
Propose, then wait:
- The chosen scoring change (whichever of b/c/d the STATE 1 data supports — the **minimal** change that lands a k in band; prefer one change over two if one suffices).
- Exact modification to `brief.robust_score()` and/or the prior-window construction. It must remain **single-source** — both `brief()` and `calibrate()` keep consuming the same function.
- Zero/near-zero cost handling, stated explicitly.
- Coverage/insufficiency semantics: what a project with too few active prior days reports (must be "no baseline", never a bogus score).
- **Note explicitly:** unlike the `robust_score` pure lift, this CHANGES scoring — `test_brief.py`'s hand-checked scoring assertions (e.g. robust_score == 10.0) WILL change and must be **re-pinned by hand**, not auto-updated to whatever the code emits.

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Run FAILS unless:
1. **The fix works (headline):** re-running `brief --calibrate` over the same real history yields at least one k ∈ {3,4,5,6,8} with flag-rate **within 2–5%**. This is the objective success criterion — if no k lands in band, the fix has failed and the goal must NOT be marked done.
2. **Hand-checked scoring:** new scoring verified on a fixture by hand (recomputed independently, not read off the implementation).
3. **Zero-cost safe:** zero/near-zero prior costs produce no NaN/inf/divide error.
4. **Insufficiency:** a project with <3 active prior days reports "no baseline", never a score.
5. **Single-source:** `brief()` and `calibrate()` both call the same scoring function — assert no second copy of the math.
6. **Re-pinned tests:** `test_brief.py` scoring assertions updated to hand-computed values, with the old values recorded in the commit message.
7. **Determinism:** same data → identical scores.

**Independent verifier:** fresh context confirms the in-band calibration result is real (re-runs it), scoring math is single-source, test re-pins are hand-derived rather than copied from output, scope-guarded, no push.

Commit on green. **NO push.**

## Run
```
# mint the goal-run first (see docs/STATE-GATE.md), then:
claude "Execute docs/goals/FIX-DETECTOR.md. STATE 1 ONLY — read-only diagnostic. Then STOP + await approval."
```

## Out of scope — later goals
- Re-promoting the anomaly flag to the brief's DEFAULT view — only after this lands in band (separate, deliberate change)
- Any output/format change (that's BRIEF-REFRAME)
- Per-user calibration for public release (PUBLISH-READY: a stranger's k must calibrate off THEIR history, never inherit this machine's)

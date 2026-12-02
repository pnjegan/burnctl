# GOAL: BRIEF-REFRAME (v2 — premise corrected)

**Target file:** `docs/goals/BRIEF-REFRAME.md`
**Single concern:** Make `burnctl brief`'s default output **descriptive first** — "where your tokens went today," per project, sorted by today's burn, with each project's movement vs its own typical day — and keep the (now-working) anomaly flag as an **annotation on top**, not the headline. NO push.

**PREMISE CHANGE — read this before using an older copy of this goal.** The earlier version of this goal demoted the anomaly flag to `--json`-only because it was noisy (k=8 still flagged 11.3%). FIX-DETECTOR (`327a3f4`, `log1p` scoring) fixed that: live calibration now gives k=5 → 4.1% and k=6 → 2.5%, both in the 2–5% band. **So the flag is trustworthy and STAYS in the default view.** This goal is now an enhancement, not a rescue: it adds a descriptive core that is useful on every project every day, with the flag marking the few rows that are genuinely unusual.

Why it still matters: a flag alone answers "is anything weird?" — most days, no, and the brief says nothing useful. A descriptive core answers "where did my tokens go?" — which is useful *every* day, flag or no flag.

## STATE 1 — read-only
Discover, report, don't assume:
- Current `brief()` return shape + every field rendered in the human table and `--json`.
- Which `test_brief.py` tests pin OUTPUT shape (these WILL change) vs SCORING (must stay green untouched — `robust_score`/`log1p` is NOT in scope here).
- Current value of `BRIEF_MAD_K` in code, and whether it matches calibration's suggestion. **Report the gap; do not change it** (setting k is a human decision — see Open Decision below).
- **Is an "active-day" filter worth it for the movement baseline?** The FIX-DETECTOR diagnostic found only ~3% idle days. Report what fraction of prior days fall below `BRIEF_MIN_COST_FLOOR` per project, and whether filtering them measurably changes the movement number. If it doesn't, use a plain prior-day median — do NOT add complexity the data doesn't justify.

**STOP.** Report output shape, which tests change, the k gap, and the active-day-filter finding. Await approval.

## STATE 2 — plan (await approval)
Propose, then wait:
- **Primary (default) output** per project for `today`: tokens, cost, cache%, and **movement** = today's cost vs the project's typical prior-day cost (median; active-day-filtered only if STATE 1 justified it), shown as a readable ratio (e.g. "×2.3 vs typical"). Descriptive — a number to read, not a verdict.
- **Sort** by today's cost descending — biggest burners first, so the answer to "where did it go" is the first line.
- **Anomaly annotation retained in the default view**: a compact marker on rows where `anomaly == true` (plus the cause), rendered as a secondary signal *on* the descriptive row — never as the row's reason for existing. `--json` keeps `robust_score` + `anomaly` + `cause` unchanged.
- **No-baseline case:** a project with too few prior days shows "no baseline" for movement, never a divide error or a fabricated ratio.
- Reuse existing scoring/attribution — **no duplicate math**, no change to `robust_score`.

Await approval.

## STATE 3 — write + assert (one concern, one commit)
Run FAILS unless:
1. **Descriptive primary:** default output lists projects sorted by today's cost desc, each with a movement figure — verified on a fixture by hand.
2. **Movement math:** median-based movement correct on a hand-checked fixture; no prior days → "no baseline", no divide error.
3. **Flag retained + subordinate:** default output still shows the anomaly marker on flagged rows, and an unflagged project still renders a full descriptive row (proves the brief is useful with zero flags).
4. **Scoring untouched:** `robust_score()` behaviour identical — its tests stay green, unmodified.
5. **JSON contract intact:** `--json` still carries `robust_score`, `anomaly`, `cause` (calibrate depends on these).
6. **Re-pinned intentionally:** changed output-shape assertions are hand-written, with old values noted in the commit message — not auto-updated to whatever the code emits.
7. **Determinism:** same data → identical output.

**Independent verifier:** fresh context confirms scoring math unchanged, the JSON contract intact, output-test changes intentional (not silent breakage), reframe is the only new surface, no push.

Commit on green. **NO push** — and verify that against the REMOTE (`git ls-remote`), not `git status` "ahead by N".

## Open decision for the human (do NOT auto-apply)
`BRIEF_MAD_K` is currently **5.0** (4.1% flag-rate — in band). Calibration *suggests* **6.0** (2.5% — nearer the band's centre). Both are defensible: 5.0 is more sensitive, 6.0 is quieter. Report the gap in STATE 1; Jegan decides whether to change it. Calibrate suggests, it never sets.

## Out of scope — later goals
- Changing `robust_score`/`log1p` scoring (done in FIX-DETECTOR)
- Setting `BRIEF_MAD_K` (human decision above)
- Watch daemon, publish-readiness, agent-eval dashboard

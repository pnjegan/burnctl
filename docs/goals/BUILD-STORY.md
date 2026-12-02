# GOAL: BUILD-STORY

**Target file:** `docs/goals/BUILD-STORY.md`
**Single concern:** Scan the repo's own history and produce `docs/BUILD-STORY.md` — a **chronological, day-by-day record of every feature built from day one to now**, each with *what* was built, *why*, *how*, and *what value it brings*. Read-only over the repo; writes exactly one doc. NO push, no code changes.

**Framing (explicit):** this is the story of **how it was built** — not a competitive comparison, not marketing. No competitor names, no positioning claims.

## THE CENTRAL RISK — read this first
A model asked to write "why we built this and what value it brings" will **invent plausible rationale** for anything it can't find. That is fabrication, and it would poison the one document meant to be a truthful record. So:

- **Every claim must be evidence-backed**, citing a commit SHA, a `file:line`, or a doc reference.
- **`what` and `how` may be derived from the code/diff** — that is observation, and is allowed.
- **`why` and `value` may ONLY come from recorded sources** — commit messages, `CHANGELOG.md`, `FOUNDING_DOC.md`, `BURNCTL_MASTER_DOC*.md`, `docs/`, session summaries, goal files, `AUDIT.md`, `TECH_DEBT.md`, `REPORT.md`.
- **Where the rationale is not recorded, the entry MUST say `rationale not recorded`.** Inferring it is a goal failure. A short honest doc beats a long invented one.

## STATE 1 — read-only survey (no writes)
Report before planning:
- The full commit range: first commit date → today, total commits, and the **distinct commit days** (this defines the day-by-day spine).
- Which sources carry recorded rationale, and roughly how much (`CHANGELOG.md` is ~314KB; `BURNCTL_MASTER_DOC_V2.md` ~98KB — report actual sizes).
- **Feasibility + cost estimate:** reading every large doc in full is expensive (the last audit goal cost ~85k tokens). Propose a **chunking strategy** — e.g. process one calendar month per pass, or commit-message-first with targeted doc lookups only where rationale is missing. **Report the estimated token cost before committing to an approach.**
- Whether pre-git history exists (e.g. `FOUNDING_DOC.md` dated before the first commit) that should open the timeline.
- Any period where commits exist but no rationale is recorded anywhere — flag these up front as future `rationale not recorded` sections.

**STOP.** Report the spine, the sources, and the cost estimate. Await approval on the chunking approach.

## STATE 2 — plan (await approval)
Propose, then wait:
- The document structure: chronological by day (or by dated phase where a feature spans days), each entry carrying **what / why / how / value / evidence**.
- The evidence citation format (SHA short-hash, `file:line`, or doc + section).
- How multi-day features and abandoned/reverted work are represented — **reverted and abandoned work stays in the story**, marked as such. A build story that only lists wins is a marketing document, not a record.
- The chunking/pass strategy approved in STATE 1, and how partial passes are stitched without duplication.
- Explicit exclusions: no competitor names, no positioning language, no invented rationale.

Await approval.

## STATE 3 — write + assert (one artifact, one commit)
Write `docs/BUILD-STORY.md`. Run FAILS unless:
1. **Evidence coverage:** every feature entry cites at least one verifiable source (SHA / `file:line` / doc reference). Assert zero uncited feature claims.
2. **No fabricated rationale:** every entry's `why` either cites a recorded source or states `rationale not recorded`. Spot-check a sample against the cited source and confirm the claim is actually supported there.
3. **Chronological coverage:** every distinct commit day in range either appears in the doc or is explicitly listed as no-feature-work. No silent gaps.
4. **Reverted work included:** at least the known reversals/abandonments appear (e.g. the cookie-sync approach, the anomaly-threshold approach superseded by log-scaling) — assert the doc is not wins-only.
5. **No competitive framing:** assert the doc contains no competitor product names and no positioning claims.
6. **Read-only:** no production code changed; the doc is the only file written.
7. **Determinism:** same repo state → same doc.

**Independent verifier:** fresh context spot-checks a random sample of entries against their cited evidence and confirms the citation genuinely supports the claim; confirms `rationale not recorded` was used rather than inference wherever sources are silent; confirms no code changed; no push.

Commit on green. **NO push** — verify against the REMOTE (`git ls-remote`).

## Out of scope
- Any code change, refactor, or fix noticed along the way (report separately; do not touch)
- Marketing/launch copy derived from this doc (later, human-written)
- Competitive analysis of any kind

# GOAL: PUBLISH-READY (audit + fresh-machine smoke — NOT the fix)

**Target file:** `docs/goals/PUBLISH-READY.md`
**Single concern:** Produce an honest, evidence-based inventory of **every place burnctl assumes THIS machine**, plus a **fresh-environment smoke test** that actually runs the CLI with no existing DB, no pm2, and a clean HOME. Deliverable: `docs/PUBLISH-READINESS.md` (classified findings) + the smoke test. **This goal does NOT fix anything and does NOT publish.** NO push, NO npm publish.

**Why audit-only:** the size of the coupling is unknown. Committing to "genericize burnctl" in one goal would either sprawl or quietly skip things. Fixes get sized as follow-on goals *from this inventory*.

**Blunt premise:** burnctl currently runs on one VPS, as root, under pm2, against a DB full of Jegan's history, with invariants asserting *his* savings and spend figures. A stranger running `npm i -g burnctl` has none of that. The gap between "works for me" and "works for anyone" is the last real unbuilt thing before launch.

## STATE 1 — read-only audit (no writes)
Enumerate, with file:line evidence, every machine-coupling. Do NOT assume the list below is complete — it is a starting checklist, not a boundary:
- **Invariants:** `INVARIANTS.md` / `check_invariants.py` — I1 and I2 assert against real savings/spend ratios from *this* DB; I3 requires a running pm2 process named `burnctl`. Which of these are meaningful for an end user at all? (Likely answer: none — they are *dev* invariants, not runtime ones. Say so plainly if that's what the evidence shows.)
- **Process manager / deploy:** `deploy.sh`, `ecosystem.config.js`, the `/api/health` endpoint, the `pm2` dependency — is any of this on the user-facing path, or is it all dev infra?
- **Paths & environment:** `db.resolved_db_path()` / `DB_PATH` and its `~/.burnctl` fallback; any absolute path; anything assuming root; `CLAUDASH_VPS_IP` / `_PORT` and other legacy env in `config.py`.
- **Data assumptions:** what happens with an **empty DB / zero history** — `brief`, `brief --calibrate`, the dashboard, the statusline. Which crash, which print something sensible?
- **Tuned-to-Jegan constants:** `BRIEF_MAD_K = 5.0` (calibrated on *this* history), cost floors, model pricing tables, hardcoded project names (e.g. the list in `why_limit.py`), account assumptions.
- **Packaging:** `package.json` `files` array + `.npmignore` — what actually ships in the tarball? Does every shipped module import cleanly without dev-only deps? Is anything sensitive or personal included?
- **Naming leakage:** the `Claudash` residue (A12 evidence already gathered) — which occurrences are user-visible.

**STOP.** Report the full inventory with evidence. Await approval. **Do not fix anything found.**

## STATE 2 — plan (await approval)
Propose, then wait:
- **Classification** of every finding: **BLOCKER** (a fresh install is broken/misleading/unsafe) · **DEGRADED** (works, but worse or confusing for a new user) · **DEV-ONLY** (never on the user path — document and leave alone).
- **The fresh-environment smoke test**: how to run the CLI in genuine isolation — temp `HOME`, no existing DB, no pm2, no `~/.claude` logs — and what "acceptable first-run behaviour" means for each command.
- The **per-user calibration** question: a stranger must calibrate `k` off *their* history, never inherit this machine's. Propose the shape (ship a sane default + make `--calibrate` part of onboarding); do not implement here.
- Rough sizing of the follow-on fix goals implied by the BLOCKER list.

Await approval.

## STATE 3 — write + assert (one artifact + one test, one commit)
Write `docs/PUBLISH-READINESS.md` and the fresh-env smoke test. Run FAILS unless:
1. **HEADLINE — fresh-install first run:** in an isolated env (temp HOME, no DB, no history, no pm2), `burnctl brief` **exits cleanly with a graceful "no data yet" message** — it must NOT traceback, NOT print a misleading zero-cost report, and NOT create anything outside its own data dir. If it currently fails this, the test records the failure as a BLOCKER and the doc says so — an honest red is a valid outcome here; a faked green is not.
2. **Coverage:** every coupling from STATE 1 appears in the doc exactly once, classified, with file:line evidence.
3. **No unclassified:** every finding is BLOCKER / DEGRADED / DEV-ONLY — no blanks.
4. **Packaging truth:** the doc lists what the npm tarball would actually contain (derived from `package.json`/`.npmignore`, not assumed), and asserts nothing personal or credential-bearing is in it.
5. **Isolation:** the smoke test does not touch the real DB, the real `~/.burnctl`, or the running pm2 daemon — assert the real DB file is byte-identical before/after.
6. **No fixes:** assert this commit changes no production behaviour — only the doc + the new test.
7. **Determinism:** same repo state → same inventory.

**Independent verifier:** fresh context confirms the smoke test truly isolates (no real-DB/pm2 contact), no finding was silently dropped or downgraded, no production code changed, and that any red result is reported honestly rather than papered over.

Commit on green. **NO push** — verify against the REMOTE (`git ls-remote`), not `git status`. **NO npm publish** (human GATE, and `daily_qa.py` exit 2 blocks publish independently).

## Out of scope — later goals, sized from this audit
- Fixing any BLOCKER found (each gets its own goal)
- Per-user calibration onboarding
- Removing/gating dev-only invariants for end users
- The actual npm publish (human gate)
- Watch daemon, agent-eval dashboard

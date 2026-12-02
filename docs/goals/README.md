# Goal contracts

Every goal in this directory is the contract a build session worked to: the
single concern, the STATE 1/2/3 gates, and — the part that matters — the
assertions that had to pass before the work could be called done. They were
written before the code and are kept unedited after it, so each one records
what was actually promised rather than what was convenient afterwards.

They lived only in the maintainer's working copy until this commit. That made
every "done when" in them unverifiable by anyone else, and one disk failure
away from gone.

Read them as history, not as a queue. A goal file is not a TODO: it describes
one past session's scope, and its "out of scope" lists name what was
deliberately left alone at that time, not what is still pending.

## The goals, in the order they were delivered

| Goal | Delivered by | What it bought |
|---|---|---|
| [BURNCTL-PROACTIVE-BRIEF](BURNCTL-PROACTIVE-BRIEF.md) | `b2cee50` (2026-07-20) | `burnctl brief` — the first proactive, cross-day per-project view, with median+MAD anomaly flagging |
| [RULE-INVENTORY](RULE-INVENTORY.md) | `e5f029c` (2026-07-20) | `docs/RULE-CLASSIFICATION.md` — every blocking rule classified GATE / FRICTION, default-to-GATE when unsure |
| [BRIEF-CALIBRATE](BRIEF-CALIBRATE.md) | `40088a2` (2026-07-21) | `brief --calibrate` — grounds the anomaly `k` in real history. Suggests; never sets |
| [LOOP-DRIVER](LOOP-DRIVER.md) | `ab9c27f` (2026-07-21) | The autonomous outer loop over `loop_runner`, dry-run only, with hard caps and a stall detector |
| [MECHANICAL-GATES](MECHANICAL-GATES.md) | `8904a88` (2026-07-22) | The STATE-3 write gate as a `PreToolUse Write|Edit` hook — see [../STATE-GATE.md](../STATE-GATE.md) |
| [GOAL-FRICTION-REMEDIES](GOAL-FRICTION-REMEDIES.md) | `00ce505` (2026-07-22) | One wet remedy armed (A3/A8 `deploy.sh`) behind a default-deny allow-list, with a dirty-tree preflight |
| [FIX-DETECTOR](FIX-DETECTOR.md) | `327a3f4` (2026-07-22) | `log1p` scoring, so a calibration `k` finally lands in the 2–5% band. Before it, no `k` did |
| [BRIEF-REFRAME](BRIEF-REFRAME.md) | `a4ad0b7` (2026-07-23) | Brief becomes descriptive-first — sorted by today's burn, movement vs typical, flag demoted to an annotation |
| [PUBLISH-READY](PUBLISH-READY.md) | `181a923` (2026-07-23) | `docs/PUBLISH-READINESS.md` — the audit that named BLOCKER-1..4, plus the fresh-env smoke test. Audit only, no fixes |
| [FIX-FRESH-BRIEF](FIX-FRESH-BRIEF.md) | `0b8bfa9` (2026-07-23) | BLOCKER-1: `brief` on a fresh install stops tracebacking, without masking a real DB failure as "no data" |
| [HARDEN-NONE-CONN](HARDEN-NONE-CONN.md) | `6a04a9c` (2026-07-23) | `tests/test_fresh_env_commands.py` — every CLI command auto-discovered and run fresh. BLOCKER-1 was one symptom of a class |
| [BUILD-STORY](BUILD-STORY.md) | `3592d18` (2026-07-23) | `docs/BUILD-STORY.md` — day-by-day record where every `why` cites a source or says `rationale not recorded` |
| [GENERICIZE-PROJECT-MAP](GENERICIZE-PROJECT-MAP.md) | `857fc79` (2026-11-09) | BLOCKER-4: maintainer project names out of shipped code; the runtime map comes from the user's own DB |

Two notes on that last row. `9011e2f` (2026-11-20) is its follow-up: shipping
`pricing.py` pulled names back into the tarball, which is how the goal's A3
test (`tests/test_tarball_no_maintainer_names.py`) earned its keep — it caught
them. `13042a4` then tracked that test, and `d28ab1e` extended it from the npm
tarball to the git surface as a shrink-only ratchet.

## Held back under the public-repo rule

One file was deliberately not copied here.

| File | Reason |
|---|---|
| `FIX-BOUNDARY-CONTAMINATION.md` | Names two of the maintainer's other projects (8 lines) and their absolute paths under the maintainer's home. This remote is public. Both names are on the `MAINTAINER_NAMES` list in `tests/test_tarball_no_maintainer_names.py`, so committing the file would also break that test's git-surface ratchet — correctly: the ratchet exists to stop exactly this. |

What that goal covered, for the record and without the names: a shared parent
`CLAUDE.md` had been left as a byte-identical copy of one project's own, so
every sibling project without its own root `CLAUDE.md` inherited that
project's scope; and a local settings file granted a standing cross-project
read into a directory walled off as a PHI boundary. Both were fixed outside
this repository — one file in a shared parent directory, one gitignored local
settings file — so neither has a commit here to cite.

Everything else was copied byte-for-byte (verified by checksum), with no
redaction. The remaining files do mention the maintainer's first name, the
`claudash` former brand, and the `/root/backups/claudash` default backup path
— all three of which this repository's tracked files already carry in
`package.json`, `LICENSE`, `README.md`, `CHANGELOG.md` and elsewhere, so no
new exposure. Judged per file, not in bulk, which is why only one was held.

## The rule for adding a goal file here

Run the git-surface guard before committing it:

```
python3 -m pytest tests/test_tarball_no_maintainer_names.py -q
```

A goal file that names a private project, or a path under someone's home
directory, does not come into this directory. Write the goal in the working
copy, and record here what was held back and why — as above. A file nobody can
explain the absence of is indistinguishable from one that was lost.

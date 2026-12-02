# GOAL: GENERICIZE-PROJECT-MAP (closes BLOCKER-4 per human decision 2026-07-23)

**Target file:** `docs/goals/GENERICIZE-PROJECT-MAP.md`
**Single concern:** The shipped package must contain ZERO maintainer project names. `PROJECT_MAP` becomes an empty/example map; real names come from the user's own data at runtime.
**Human decision already made:** genericize + auto-discover. Do not re-litigate; do not propose shipping the names.

## STATE 1 — read-only inventory (no writes)
1. Build the authoritative name list: every distinct maintainer project name currently hardcoded. Known sites: `config.py`, `why_limit.py`, `fix_generator.py` — but ENUMERATE, don't trust the hint (HARDEN-NONE-CONN proved hints undercount): `grep -rn` each known name across every file `package.json files[]` would ship, PLUS docs/templates/fixtures that ship. Record path:line for every hit.
2. For each hit, classify what breaks if the name vanishes:
   - pure display/label → safe to drop
   - lookup key feeding logic (why_limit thresholds, fix_generator templates) → needs a default path
   - test fixture → move to test-local data, never shipped
3. Design note (short, for approval): auto-discovery mechanism = populate the map at runtime from distinct `project` values already in the user's `sessions` table; unmapped project → identity mapping (name passes through as-is); optional user override file in the user's config dir (NOT the package dir — don't recreate BLOCKER-2's mistake). Maintainer's own machine keeps identical behaviour via the same mechanism — his names are in his DB, so nothing regresses locally by construction, not by a special case.
4. Output: hit table + per-hit disposition + the mechanism note. **STOP. Human approval.**

## STATE 2 — plan
- Exact edits per file; where a default/fallback replaces a named branch, show before/after behaviour for (a) a fresh user, (b) the maintainer's populated DB.
- New tests to add (see A3/A4). **STOP. Human approval.**

## STATE 3 — implement + assert
- A1 (the teeth): `npm pack` the tarball, extract, and grep it for EVERY name on the STATE-1 list → zero hits. This is the machine-checkable definition of done.
- A2: fresh-env harness (`tests/test_fresh_env_commands.py`) still zero crashes — empty map must not introduce a new fresh-install failure class.
- A3: new regression test — tarball-name-scan as a permanent test (auto-uses the name list) so a future commit can't reintroduce a name silently.
- A4: behaviour parity on the maintainer DB — `brief`/`why_limit`/`fix_generator` outputs byte-identical (or diff explained line-by-line) before vs after.
- A5: full suite green; nothing weakened, no test deleted to get green.
- A6: no push (verify against REMOTE per B7); no publish.
- Independent verifier re-runs A1 and A4 from scratch.

## Out of scope
No BLOCKER-2 fix here (different concern, even though config-dir thinking overlaps — note findings for it instead). No BLOCKER-3 paths. No docs rewrite beyond touched references.

## Runner notes
- B8 guard: if auto-discovery computes any ratio/threshold per project, check the denominator before first test run.
- Judgement goal (mechanism design) → keep human gates at both STATE transitions; do not mint straight through.

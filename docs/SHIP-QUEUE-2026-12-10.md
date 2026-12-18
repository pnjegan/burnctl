# SHIP QUEUE — 2026-12-10

Read-only audit of `v5.0-session-1` ahead of the 4.6.0 ship. Every claim below
cites a SHA, a `file:line`, or a command output captured this session.

**Environment note (material):** `~/Projects/burnctl` did not exist on this
machine. The repo was cloned fresh from `origin` per STATE 0's fallback.
`origin/v5.0-session-1` tips at `4de9515`, which is exactly the SHA the task
named, so the base is the intended one — but **any uncommitted or unpushed work
from a previous local session is not present here and is not represented in this
audit.**

---

## 1. Which commit carries the "Release 4.6.0" code

**`4de9515150873f79cf7e2abef91726280b38149c`** — and it is the tip of
`v5.0-session-1` itself.

The premise in the task ("`4de9515` … is NOT a Release commit — find where 4.6.0
really is: stage23? recovery/2026-12-05?") does not hold:

- `git log -1 4de9515` → subject is literally `Release 4.6.0`, authored
  2026-12-02 21:18:54 +0530.
- `git log --all --grep='4\.6\.0' --oneline` returns **exactly one** commit:
  `4de9515`. There is no second 4.6.0 commit anywhere in the repo.
- **`stage23` and `recovery/2026-12-05` do not exist.** All refs, local and
  remote: `main` (`677be13`), `v5.0-session-1` (`4de9515`),
  `release/v4.5.8` (`f953b0f`), `debt-loop-2026-07-18` (`743b2d1`).
  `git for-each-ref | grep -Ei 'stage23|recovery'` → no matches.

  > **Correction, 2026-12-18.** The bullet above is wrong as written. The
  > command and its output are accurate, but they searched one fresh clone of
  > GitHub `origin`, and "do not exist" was stated about the world. Both
  > branches exist elsewhere:
  >
  > - `stage23` is `refs/heads/stage23 → 26b2736` in the server's bare repo
  >   `/srv/repos/burnctl.git`, and in the preserved bundles. It carries the
  >   `agents` and `capture-check` work of 2026-10-12/13.
  > - `recovery/2026-12-05` is the branch checked out in the server's working
  >   copy, HEAD `119307a`.
  >
  > GitHub had four branches and no `stage23` when last measured, on
  > 2026-12-16; it was not re-queried for this note. The audits say `stage23`
  > was never pushed there; for `recovery/2026-12-05` that is an inference from
  > where it was found. Evidence: `docs/audits/BURNCTL-MISSING-FEATURES.md` §0,
  > which says this document's line 27 "had already recorded the same
  > negative", and `docs/audits/BURNCTL-RECOVERY-ADDENDUM-2026-12-16.md` §1.1.
  > `docs/audits/` is gitignored, so both files exist on the maintainer's
  > machine and not in this repository.
  >
  > What still holds: `4de9515` is the only commit whose subject is
  > `Release 4.6.0`, and the 4.6.0 code is the commits beneath it on this
  > branch. What does not hold is the closing sentence of this section,
  > "Nothing is missing or stranded on another branch": the `stage23` work is
  > on no branch GitHub has, and is not part of 4.6.0.

What is true is the narrower thing the commit says about itself:

> INCOMPLETE as a release commit: it does not carry the version string. […]
> A human must set `"version": "4.6.0"` in package.json […] before tagging or
> publishing. Until then `burnctl --version` reports 4.5.9.

`git show --stat 4de9515` confirms it touched **one file**: `CHANGELOG.md`
(+126 lines, the `## v4.6.0` section now at `CHANGELOG.md:4506`). So the 4.6.0
*code* is the 57 commits already merged beneath this tip; the release commit
adds only the notes. Nothing is missing or stranded on another branch — the one
absent artifact is the version string, which is fix (a) below.

## 2. Current package.json version

**`4.5.9`** (`package.json:3`). Also the live npm `latest`
(`npm view burnctl version` → `4.5.9`), so nothing has been published yet.

`_version.py` reads `package.json` as the single source, and `cli.py:13`,
`server.py:33`, `mcp_server.py` and `bin/burnctl.js:9` all read from there — so
one edit propagates to every surface.

## 3. `python3 daily_qa.py` — reproduction of exit 2

Ran it. **Exit code 2**, `dod_count=6  ok_count=7  wow_count=9`.

The exit came from the **DOD tally**, not the unreadable-DB guard:

```python
# daily_qa.py:969-970
if any(r["status"] == DOD for r in results):
    sys.exit(2)
```

The other exit-2 site (`daily_qa.py:986`, the `UnusableDatabase` handler) **did
not fire**: no DB exists on either resolver path in a fresh clone, and an absent
DB is explicitly allowed (`daily_qa.py:936-938`), so the pre-sweep gate was
skipped. Verified: `db.resolved_db_path()` → `None`.

The 6 DOD checks split into three distinct causes. **Only one is a product
defect, and none can be turned green by a commit on this branch.**

### 3a. `work-timeline` and `work-timeline 7d` — the real defect (2 DOD)

```
### work-timeline — DOD
- kind: `npx`  arg: `work-timeline`  exit: `0`  elapsed: 0.58s
- evidence: showing real timeline from fresh /tmp
```

The failing check, quoted in full:

```python
# daily_qa.py:213-224
def score_work_timeline(exit_code, output):
    """Strict: work-timeline from /tmp MUST say no DB (BUG-1 regression guard)."""
    ...
    if "SURFACE PATTERN" in output or "Work Intelligence" in output:
        return DOD, "showing real timeline from fresh /tmp"
```

Reproduced the underlying command directly from an empty directory:

```
$ cd <fresh empty dir> && npx burnctl@latest work-timeline
  claude_ai_snapshots rows: 0  (need >= 5)
  sessions rows: 6983
  …
  Dec 10 Work Intelligence
```

`sessions rows: 6983` from a "fresh" directory. **Root cause — this is
blocker (d), not a separate bug.** `db.py:11` makes the DB package-local:

```python
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "usage.db")
```

Under `npx` the package directory is the npm cache, so the DB is at
`~/.npm/_npx/d0dddc77cc2caad7/node_modules/burnctl/data/usage.db` — present,
4.6 MB, 25 tables, 6,983 sessions, **mtime 2026-12-08 18:28** (an earlier npx
run created it; this session's run only read it). The check's premise — that
running from a fresh `/tmp` means "no DB" — is structurally false while the DB
follows the *package* rather than the user: cwd is irrelevant to resolution.

### 3b. `api/health`, `api/stats`, `api/projects` — environmental (3 DOD)

`evidence: HTTP -1` on all three. `run_curl` (`daily_qa.py:63`) targets
`DASHBOARD = "http://localhost:8080"` (`daily_qa.py:26`); no dashboard is
running here. On the maintainer's host these are served by the pm2 process in
`ecosystem.config.js`. Not a code defect.

### 3c. `researcher-staleness` — environmental (1 DOD)

`evidence: research-reports/ directory missing — burnctl-researcher not set up`.
Depends on an external agent's output directory that a fresh clone has no reason
to contain. Not a code defect.

### 3d. Structural finding — daily_qa cannot gate this release

`run_npx` (`daily_qa.py:46-49`) shells out to **`npx burnctl@latest`** — the
*published* package, currently 4.5.9. All ~20 npx checks therefore measure the
artifact already on npm, not the working tree. The 4.6.0 notes say so
themselves (`CHANGELOG.md:4628-4631`):

> The published npm package is 4.5.9 until a human runs `npm publish`, so
> `brief`, `import-chats`, the fresh-install fixes and the shipped rate table
> reach users only at that point.

So `daily_qa.py` used as a pre-publish gate is circular: the fresh-install fixes
in this release are invisible to it until the release ships. **Treat exit 2 as
expected for a pre-publish, no-dashboard, fresh-clone environment.** Chasing it
to 0 locally is not achievable and not meaningful.

## 4. Remaining launch blockers — confirmed status

### PROJECT_MAP still has real project names? — **NO. Already done.**

- `config.py:69` → `PROJECT_MAP = {}`, preceded by a commented worked example
  (`config.py:50-67`).
- `why_limit.py` masks **every** project to a stable `Project N` with
  `--reveal` for the DB owner, rather than keeping an allowlist
  (`CHANGELOG.md:4148-4160`).
- Two permanent guards already exist and pass:
  `tests/test_project_map_parity.py` (asserts `config.PROJECT_MAP == {}` ships
  empty) and `tests/test_tarball_no_maintainer_names.py` (the A1/A3 teeth from
  `docs/goals/GENERICIZE-PROJECT-MAP.md` — packs the tarball and greps it).
- The goal's auto-discovery requirement is satisfied by mechanism rather than
  new code, and this was decided and verified post-deploy
  (`CHANGELOG.md:4197-4204`): `account_projects` in the DB is the source of
  truth, `db.sync_project_map_from_config` is UPSERT-only with no prune, so
  emptying the config seed cannot delete a mapping; `db.py:921-933` falls back
  to `config.PROJECT_MAP` only when the table is empty.

**No work required.** Item (c) of the queue is a no-op; re-doing it would risk
reintroducing the names this goal removed.

### Package-local root-owned DB path? — **YES, still open. Confirmed.**

`db.py:11` resolves the DB from the installed module's own directory, and
`init_db()` (`db.py:157-158`) *creates* it there:

```python
def init_db():
    conn = _open_or_create(DB_PATH)
```

Consequences, in order of severity:

1. **A global install cannot create its DB.** `npm i -g burnctl` puts the
   package under a root-owned prefix (e.g. `/usr/local/lib/node_modules`);
   `_open_or_create` does `os.makedirs(os.path.dirname(path))` + `sqlite3.connect`
   there, so a non-root user gets a permission error on first run.
2. **Under `npx`, user data lands in a disposable cache** — demonstrated in §3a:
   6,983 sessions sitting in `~/.npm/_npx/<hash>/`, which npm may evict at any
   time, and which a `burnctl@latest` bump silently orphans.
3. `get_db_size_mb()` (`db.py:1761-1763`) stats `DB_PATH` rather than the
   resolved path, so it reports `0` whenever the real DB is the `~/.burnctl` one.

The tension to respect: resolving from the installed file's own location was a
**deliberate** 4.6.0 change — "The database is resolved from the installed
file's own location, so burnctl finds its data regardless of which directory you
run it from (`8a674e9`)" (`CHANGELOG.md:4549-4551`). And the maintainer's live
**81 MB** DB is itself at that package-local path (`CHANGELOG.md:4185-4190`).
A naive flip of the resolution order in `resolved_db_path()` (`db.py:106-116`)
would make burnctl stop seeing that 81 MB database.

**So the fix must separate reads from creates:** keep honouring an existing
package-local DB (back-compat, maintainer unaffected), but never *create* a new
one inside the package — new installs create under the user's own directory.

### STORY-RENDER done? — **NOT DONE, AND NOT SPECIFIED.**

- `grep -rn 'STORY-RENDER\|STORY_RENDER\|story-render'` across the repo →
  **zero hits.** There is no goal contract, no spec, no tracking entry.
- `docs/BUILD-STORY.md` **does** exist (32 KB), and its goal contract
  `docs/goals/BUILD-STORY.md` is satisfied — that goal explicitly writes
  "exactly one doc" and puts anything downstream out of scope ("Marketing/launch
  copy derived from this doc (later, human-written)").

"page from `docs/BUILD-STORY.md` + drift test" is not enough to build against:
the output target (dashboard route? static HTML in `templates/`? a Markdown
page?), the audience, and what the drift test asserts (byte-identical
regeneration? section-set parity? evidence-citation coverage?) are all
undetermined, and the existing goal's own framing bars inventing them. **Needs a
one-paragraph spec from Jegan before any code.** Flagged, not guessed.

## 5. Ordered fix list

| # | Fix | One-line change | Status |
|---|-----|-----------------|--------|
| a | Version string | Set `package.json:3` to `4.6.0`; add a test tying the version to a `## v<version>` CHANGELOG heading and to `_version.VERSION`. | **DO NOW** — RED→GREEN available: no `4.5.9` heading exists, `## v4.6.0` does (`CHANGELOG.md:4506`). |
| d | DB path | `init_db()` creates under `~/.burnctl/data/usage.db`; `resolved_db_path()` still *reads* an existing package-local DB first; `get_db_size_mb()` uses the resolved path. | **DO NOW** — root cause proven in §3a/§4. |
| b | daily_qa exit 2 | — | **NOT FIXED, and not fixable here.** See §7a: the original diagnosis of the *mechanism* was right, the conclusion that (d) closes it was wrong. |
| c | PROJECT_MAP | — | **ALREADY DONE** — no commit. |
| e | STORY-RENDER | — | **BLOCKED on spec** — §4. |

## 6. Test baseline — the suite is NOT green before any change

`python3 -m pytest tests/ -q` →
**`2 failed, 384 passed, 1 skipped, 100 subtests passed`** (387 collected,
matching the "Test suite 329 → 387" line at `CHANGELOG.md:4612`).

Both failures are **macOS-only test-portability bugs, not product defects.**
`/var` is a symlink to `/private/var` on this host, and `tempfile.mkdtemp()`
returns the `/var/...` spelling while `os.path.abspath(__file__)` returns the
`/private/var/...` one:

```
mkdtemp returns : /var/folders/6w/…/T/proof-kz2u9nw4
realpath        : /private/var/folders/6w/…/T/proof-kz2u9nw4
startswith match: False
```

1. `tests/test_publish_smoke.py:127` —
   `assertTrue(info["DB_PATH"].startswith(self.tmp))` compares the two
   spellings. Lines 129-130 of the *same test* already use `os.path.realpath()`
   on both sides; line 127 simply missed it.
2. `tests/test_unusable_db_one_path_form.py:57` — masks the sandbox with
   `re.sub(r"/tmp/[^/]+/", "<sandbox>/", line)`, which never matches a macOS
   temp path, so all 31 commands yield 31 distinct "forms" and the assert reads
   `31 != 1`. The product output is in fact identical across all 31.

Both would pass on Linux, which is where this suite has been run. **Flagged as
pre-existing, out of this queue's scope** — they are not caused by 4.6.0 and
fixing them is a separate, independent change. "Full suite green" below therefore
means **no new failures beyond these two**, and that is stated explicitly at the
gate rather than papered over.

Also note: no `pytest` is installed for any interpreter on this host
(`python3` is 3.15.2). The suite was run from a throwaway venv at
`/private/tmp/claude-501/s/558394477602/scratchpad/venv`. `npm test` →
`scripts/check.sh` → `python3 -m pytest` will fail on this machine until
`pytest` is installed into the interpreter `python3` resolves to.


---

# 7. Final status — corrections and the gate

Five commits on `v5.0-session-1`, nothing pushed. Two independent verifiers
(fresh context, adversarial) reviewed fixes (a) and (d); both found real
problems, and the problems they found are recorded here rather than only in the
commits that caused them.

## 7a. CORRECTION: fix (d) does NOT fix daily_qa's exit 2

§3a and §5 originally concluded that because the `work-timeline` DOD is caused by
the package-local DB, fixing the DB path would close it. **That conclusion was
wrong**, and `d65b06d` retracts it.

The diagnosis of the mechanism stands: `work-timeline` printed `sessions rows:
6983` from an empty directory because `db.py` resolved the DB from the package,
and the warm npx cache held one. What does not follow is that fix (d) makes the
check pass. Resolution is cwd-independent before **and after** the fix — that is
deliberate (`8a674e9`) and is preserved. Verified after the fix, with a database
only under HOME and cwd `/private/tmp`:

```
resolved = <HOME>/.burnctl/data/usage.db
size_mb  = 4.39
```

So `score_work_timeline`'s premise — "work-timeline from /tmp MUST say no DB"
(`daily_qa.py:214`) — is unsatisfiable for **any** user who has data, in any
directory. The check conflates "fresh directory" with "fresh install", and only
the second was ever a thing burnctl could detect. Rung 2 of the new resolver
also still honours an existing npx-cache DB by design, so the specific DOD that
exposed all this still fires on this machine.

What fix (d) genuinely changes: no **new** database is created inside a package
directory. The stale 4.6 MB cache DB at
`~/.npm/_npx/d0dddc77cc2caad7/node_modules/burnctl/data/usage.db` is untouched —
it holds real session data and deleting it is not a code change to make
unprompted. Clearing it is a one-line operator action if you want that check to
go green on this host.

**Therefore item (b) has no code fix.** Either `score_work_timeline` should be
rewritten to test what it means (a fresh *install*: no DB on any resolver path,
which it can assert directly instead of inferring from cwd), or the npx-based
checks should be dropped from the pre-publish gate because they measure the
published artifact (§3d). Both are design decisions, not fixes.

## 7b. CORRECTION: the test-count baseline

§6's `384 passed, 2 failed` is correct **for `4de9515`**, the session's starting
point. It was then wrongly reused in `0c0a3b9`'s message as that commit's own
baseline. The per-commit figures, measured in-repo:

| Tree | passed | skipped | failed |
|---|---|---|---|
| `4de9515` (session start) | 384 | 1 | 2 |
| `90fd47b` (parent of the DB fix) | 391 | 1 | 2 |
| `0c0a3b9` (DB fix) | 396 | 1 | 1 |
| `d65b06d` (hardening) | **400** | **1** | **1** |

A `git archive` export reads one lower, because
`tests/test_tarball_no_maintainer_names.py` skips without a git work tree.

## 7c. The one remaining failure, unchanged all session

`tests/test_unusable_db_one_path_form.py::OnePathForm::test_message_is_identical_across_db_backed_commands`
— macOS-only, pre-existing, untouched by any commit here, and not a product
defect: the sandbox mask at `:58` is the literal `r"/tmp/[^/]+/"`, which never
matches macOS's `/private/var/folders/.../T/...`, so 31 identical messages read
as 31 distinct forms. The product output is in fact identical across all 31
commands. Fixing it is a one-line change to the mask, deliberately left out of
this queue as unrelated to 4.6.0.

The session's other starting failure, `tests/test_publish_smoke.py:127`, is now
green: fix (d) resolves `DB_PATH` through the sandbox's own HOME instead of a
realpath'd package directory, so the prefix comparison holds.

## 7d. Open decision for Jegan — the one thing that should not ship unratified

Fix (d) changes the default data location **for every new install**: a fresh
install now creates `~/.burnctl/data/usage.db` instead of
`<package>/data/usage.db`. Existing installs are provably unaffected (rung 2
honours any package-local DB; a verifier confirmed this against a copy of the
real 6,983-session database, byte-identical resolution before and after). But
once published, new users' data starts landing in the new place, and that is
hard to walk back.

The narrower alternative, if you prefer minimum change: create package-local
when the directory is writable and fall back to `~/.burnctl` only when it is
not. That fixes the root-owned install named in the blocker and nothing else —
it leaves `npx` users' data in the disposable npm cache. It is a two-line
change to `_default_db_path()`.

## 7e. Checks before you publish, found while working

- **`npm whoami` → `ENEEDAUTH`.** npm is not authenticated on this machine;
  `npm publish` will fail until `npm login`.
- **`pytest` is not installed for any interpreter here** (`python3` is 3.15.2),
  so `npm test` → `scripts/check.sh` cannot run. This session used a throwaway
  venv. Install pytest into the interpreter `python3` resolves to before relying
  on the repo's own gate.
- **Verify the production host's layout before deploying (d).** The 81 MB
  database this fix is careful not to move is documented at
  `CHANGELOG.md:4185-4190` as `/root/projects/...`, i.e. a different host; there
  is no 81 MB DB on this machine (`data/` here holds only `.gitkeep`). On any
  host where `<repo>/data/usage.db` exists, rung 2 keeps it. On a host where it
  does **not**, burnctl will now start a fresh DB at `~/.burnctl` rather than
  create the old one — so confirm the file is there before restarting any pm2 or
  cron job that runs from a checkout.
- **Two documents now contradict the code and were left alone**, being outside
  this queue: `docs/PUBLISH-READINESS.md:79` states gate D5 as "No `BURNCTL_DB`
  env override … No escape hatch when the package dir is unwritable" — fix (d)
  implements both; and `README.md:292`/`:325` still tell users their data is at
  `data/usage.db`.

## 7f. Items not done

- **(b) daily_qa exit 2** — no code fix exists; needs a design decision (§7a).
- **(c) PROJECT_MAP** — already done before this session (§4). No commit.
- **(e) STORY-RENDER** — blocked on a spec. Zero references in the repo; the
  output target and what a drift test would assert are undetermined (§4).

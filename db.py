import sqlite3
import json
import os
import stat
import sys
import time
import re

from crypto import decrypt as _crypto_decrypt

_PKG_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "data", "usage.db")


def _user_home():
    """The user's home, even when HOME is set but empty.

    os.path.expanduser("~/x") returns "/x" for HOME="", so a wrapper that
    exports an empty HOME would place the database at /.burnctl -- which then
    fails with "Read-only file system" on a mac. An empty HOME is treated as an
    absent one, which expanduser already resolves through the pwd database.
    """
    if os.environ.get("HOME"):
        return os.path.expanduser("~")
    try:
        import pwd
        return pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError, AttributeError):
        return os.path.expanduser("~")


_USER_DB_PATH = os.path.join(_user_home(), ".burnctl", "data", "usage.db")


def _is_regular_file(path):
    """True iff path is a regular file.

    os.path.exists() also answers True for a DIRECTORY named usage.db, which
    then propagates as a raw sqlite3.OperationalError out of _open_or_create
    instead of this module's UnusableDatabase.

    KNOWN LIMIT, not solved here: when the containing data/ directory is not
    traversable -- the root-owned install this function exists for -- a stat
    cannot distinguish "no database" from "a database I may not examine", and
    this returns False either way. A populated but unreadable package-local DB
    therefore goes unnoticed and a new one is created under the user's home. The
    pre-existing behaviour was a bare PermissionError, which was louder but
    equally unrecoverable. Surfacing it as UnusableDatabase needs a resolution
    path that can report rather than only return, which is a wider change than
    this one.
    """
    try:
        return stat.S_ISREG(os.stat(path).st_mode)
    except OSError:
        return False


_IDENTIFYING_TABLE = "sessions"

# The wording for a file that IS SQLite but is not one of ours. Distinct from a
# corrupt file's reason (which comes from sqlite3), so a reader can tell "this
# is rubble" from "this is somebody else's database, or a placeholder".
_NOT_A_BURNCTL_DB = (
    "file is an empty or non-burnctl SQLite database (no %s table)"
    % _IDENTIFYING_TABLE)


def _has_identifying_table(conn):
    """True iff this connection's database carries burnctl's own table."""
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
            (_IDENTIFYING_TABLE,)).fetchone()
    except sqlite3.DatabaseError:
        return False
    return bool(row and row[0])


def _is_empty_sqlite_db(path):
    """True ONLY for a file that is a valid SQLite database holding NOTHING.

    This is the single case rung 2 must pass over, and the reason it is drawn
    this narrowly matters:

      * EMPTY (valid SQLite, zero schema objects) -- a placeholder. It carries
        no data, so skipping it cannot lose anything, and adopting it masked the
        user's real database entirely. Measured 2026-12-16: a read-only audit,
        under written instruction not to write to any database, ran one
        reporting command from inside the repository and initialized a 26-table
        schema into the 0-byte data/usage.db shipped there.

      * CORRUPT / not SQLite at all -- NOT skipped, deliberately. It may be a
        damaged real database. Selecting it anyway is what lets the existing
        UnusableDatabase machinery NAME it; falling through would quietly answer
        from a different database and hide the damage.

      * POPULATED, or unreadable, or anything else -- also not skipped, so rung
        2's compatibility guarantee is untouched.

    Opened read-only, so this can never CREATE OR ALTER THE DATABASE ITSELF.

    KNOWN LIMIT, measured not assumed: opening a WAL-mode database read-only
    makes SQLite create its -shm and -wal side files, and read-only is not
    enough to prevent that. A valid-but-empty WAL-mode file therefore gains two
    side files beside it, even though this correctly skips it. The database is
    untouched and the side files carry its 0600 permissions; only the 0-byte
    case, which is the trap this exists for, avoids the open entirely.

    Do NOT "fix" that with immutable=1. Measured: against a real database whose
    schema sits in an un-checkpointed WAL, mode=ro reports 1 schema object and
    mode=ro&immutable=1 reports 0 -- so immutable=1 would make this skip a
    POPULATED database, which is precisely the data-masking failure the
    predicate exists to prevent. nolock=1 cannot open a WAL database at all.
    """
    # A 0-byte file is empty by definition -- no open, so the common case (the
    # placeholder this exists to skip) creates nothing whatsoever.
    try:
        if os.path.getsize(path) == 0:
            return True
    except OSError:
        return False
    # Percent-encode: a '?' or '#' in the path would otherwise be parsed as the
    # URI's query or fragment, and SQLite would open a DIFFERENT file -- which,
    # being absent, reads as "empty" and would make this skip a real database.
    # surrogateescape, not strict: an undecodable byte in the install path would
    # otherwise raise UnicodeEncodeError out of this module AT IMPORT TIME, in
    # the one module whose purpose is that no raw traceback escapes.
    from urllib.parse import quote
    try:
        conn = sqlite3.connect(
            "file:%s?mode=ro" % quote(path, errors="surrogateescape"), uri=True)
    except (sqlite3.Error, UnicodeError, ValueError):
        return False          # cannot even open it -- not our "empty" case
    try:
        row = conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError:
        return False          # corrupt, not empty -- let rung 2 report it
    finally:
        conn.close()
    return bool(row) and row[0] == 0


def _explicit_db_path():
    """$BURNCTL_DB, expanded, or None when it is unset or blank.

    Deliberately does NOT validate: _default_db_path() owns the absolute-path
    rule and raises there, at import, once. Re-raising from here would turn
    every later resolution into a second chance to explode.
    """
    env = (os.environ.get("BURNCTL_DB") or "").strip()
    return os.path.expanduser(env) if env else None


def _default_db_path():
    """Where THIS install keeps its database. Reads stay compatible; creates
    stay out of the package.

    Resolving a database from the installed module's own location is deliberate
    (`8a674e9`) and is kept -- it is what lets burnctl find its data regardless
    of which directory you run it from. CREATING one there was the bug:
    init_db() called _open_or_create(DB_PATH), so a fresh install wrote inside
    the package directory, with two consequences.

      * `npm i -g burnctl` installs under a root-owned prefix, so
        _open_or_create's makedirs + connect raise PermissionError for a
        non-root user on first run -- the install simply cannot make its DB.
      * Under `npx` the package directory IS the npm cache, so user data lands
        in disposable storage. Measured 2026-12-10: 6,983 sessions in
        ~/.npm/_npx/<hash>/node_modules/burnctl/data/usage.db, which a cache
        eviction or a version bump orphans silently. The same mechanism is why
        `work-timeline` printed a real timeline from an empty directory, which
        daily_qa.py:213 scores DOD as a BUG-1 regression.

    Order, and why each rung is where it is:

      1. $BURNCTL_DB -- an operator or a sandbox saying so explicitly wins over
         any inference.
      2. An existing package-local data/usage.db that is not an EMPTY
         placeholder. Every install predating this function keeps
         its data there, the maintainer's live 8.8 MB file among them. Honouring
         an existing POPULATED file is what makes this change incapable of
         losing anybody's data: nothing is moved, nothing is migrated, and a
         populated install resolves exactly where it did before. The ONLY case
         no longer honoured is an empty placeholder, which carries no data to
         lose and used to mask the real database entirely. A CORRUPT file is
         still selected here, so it gets named rather than silently bypassed.
      3. ~/.burnctl/data/usage.db for everyone else -- already this module's
         second known layout, so a new install lands on an established path
         rather than an invented one.
    """
    env = (os.environ.get("BURNCTL_DB") or "").strip()
    if env:
        expanded = _explicit_db_path()
        if not os.path.isabs(expanded):
            # os.path.abspath() would anchor it to the cwd, so one BURNCTL_DB
            # would name a different database from each directory -- exactly the
            # cwd-dependence `8a674e9` removed and this function's second rung
            # exists to preserve. Loud beats silently splitting someone's data
            # across two files; the variable is opt-in, so only a deliberate
            # setting can reach this.
            raise ValueError(
                f"BURNCTL_DB must be an absolute path, got {env!r}")
        return expanded
    if _is_regular_file(_PKG_DB_PATH) and not _is_empty_sqlite_db(_PKG_DB_PATH):
        return _PKG_DB_PATH
    return _USER_DB_PATH


DB_PATH = _default_db_path()


class UnusableDatabase(sqlite3.DatabaseError):
    """An existing DB file that cannot be opened (corrupt, truncated, not a
    SQLite file, unreadable perms).

    Mechanism-distinct from "no DB yet": get_conn() returns None when no file
    exists on any known path, and raises THIS when a file exists but SQLite
    cannot use it. Carries the path and the underlying reason so every caller
    renders the one shared user-facing line (unusable_db_message) instead of
    leaking a raw sqlite3 traceback. Subclasses sqlite3.DatabaseError so
    existing `except sqlite3.Error` callers keep working.
    """

    def __init__(self, path, reason):
        # Absolute, always. A caller that resolved a cwd-relative path would
        # otherwise print the same missing file under a second spelling, and
        # the reader could not tell whether two commands disagree about the
        # file or only about how to print it.
        self.path = os.path.abspath(path)
        self.reason = str(reason)
        super().__init__(f"cannot open database at {path}: {self.reason}")


def unusable_db_message(exc):
    """THE single user-facing wording for an unusable DB. One wording, one
    place: cli.py, burn_rate.py and the backup path all print this."""
    return f"  burnctl: cannot open database at {exc.path}: {exc.reason}"


def _reject_schema_less_before_opening(path):
    """Raise UnusableDatabase for a schema-less file WITHOUT writing to it.

    _open_or_create runs `PRAGMA journal_mode=WAL`, and on an empty database that
    pragma WRITES a header -- measured 2026-12-16: a read-only `stats` against an
    explicitly named 0-byte file took it from 0 to 4,096 bytes before the schema
    check could reject it. A read command must not modify a database it is about
    to refuse, so the question is asked read-only and asked FIRST.

    A corrupt or unopenable file is deliberately left to _open_or_create, so its
    existing wording (the reason string sqlite3 supplies) is unchanged.
    """
    from urllib.parse import quote
    try:
        conn = sqlite3.connect(
            "file:%s?mode=ro" % quote(path, errors="surrogateescape"), uri=True)
    except (sqlite3.Error, UnicodeError, ValueError):
        return
    try:
        if _has_identifying_table(conn):
            return
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlite3.DatabaseError:
            return        # corrupt, not schema-less -- not this function's call
    finally:
        conn.close()
    raise UnusableDatabase(path, _NOT_A_BURNCTL_DB)


def require_burnctl_schema(conn, path):
    """Reject an openable-but-schema-less database on a READ path.

    _validate_or_raise proves a file is SQLite by reading sqlite_master, which a
    0-byte file passes -- so "openable but schema-less" fell between "fine" and
    "corrupt". brief raised a raw `no such table: sessions` and stats a raw
    `no such table: accounts`, while statusline printed a confident $0/hr with a
    tick. One state, one wording, decided here.

    Deliberately NOT inside _validate_or_raise: init_db() opens a brand-new
    empty database and then creates the schema, which is legitimate. Only the
    read paths (get_conn, burn_rate's opener) call this.
    """
    if not _has_identifying_table(conn):
        conn.close()
        raise UnusableDatabase(path, _NOT_A_BURNCTL_DB)


def _lock_db_file(path=None):
    """Enforce 0600 perms on the SQLite file and its WAL/SHM side files.
    The DB holds plaintext claude.ai session keys and the dashboard/sync
    auth tokens — it must not be world-readable."""
    if path is None:
        path = DB_PATH
    for suffix in ("", "-wal", "-shm"):
        p = path + suffix
        if os.path.exists(p):
            try:
                os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                pass


def _open_or_create(path):
    """Open or create SQLite connection at path with WAL pragmas + perm-locking.

    Internal helper. Used by get_conn() (after existence check) and by
    init_db() (for first-time creation). Does NOT initialize schema.
    """
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    # VALIDATE BEFORE ANY PRAGMA. sqlite3.connect() does not read the file, so
    # the first statement is what fails on a garbage/truncated file -- that used
    # to be `PRAGMA journal_mode=WAL`, whose raw sqlite3.DatabaseError escaped
    # as a traceback out of every command that goes through init_db().
    _validate_or_raise(conn, path)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.DatabaseError as e:
        conn.close()
        raise UnusableDatabase(path, e) from e
    _lock_db_file(path)
    return conn


def _validate_or_raise(conn, path):
    """Prove the file behind `conn` is a usable SQLite DB, or raise
    UnusableDatabase. A catalogue read is the cheapest statement that touches
    the header."""
    try:
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as e:
        conn.close()
        raise UnusableDatabase(path, e) from e


def connect_existing(path):
    """Open an EXISTING db file for reading, validated.

    THE one opener for the module-local ``load_db()`` pattern
    (overhead_audit.py and the audits that copied it): each used a bare
    sqlite3.connect(), so an unreadable DB surfaced as a different raw
    traceback per command. Raises UnusableDatabase, which cli.main() renders
    as the single shared line."""
    conn = sqlite3.connect(path)
    _validate_or_raise(conn, path)
    return conn


def resolved_db_path():
    """The first EXISTING burnctl DB path across install layouts, or None.

    SINGLE SOURCE of the resolution ORDER. get_conn() consumes this rather than
    duplicating the candidate list, so any path-integrity proof (e.g. the A11
    identical-DB-path obligation) validates the exact order the real code opens.

    $BURNCTL_DB gets NO second candidate. This loop used to run for it too, so
    an override naming a file that does not exist fell through to
    _USER_DB_PATH, and every read command answered from ~/.burnctl's database --
    one the operator had not named and was not told about. Measured 2026-12-16,
    same command and same missing override, the only variable being whether a
    HOME database existed: present -> "Personal (Max) (MAX $100.0/mo)";
    absent -> "No burnctl data yet". An operator who names a database now gets
    THAT database or none, never a different one.

    WHAT THIS DOES NOT DO, measured, so the guarantee is not read as wider than
    it is: a MISSING override is not NAMED. Returning None puts the read
    commands on their existing no-database wording, which says "No burnctl data
    yet. Run `burnctl scan`" and never prints the path. So `BURNCTL_DB=/srv/usage.bd`
    (a typo for .bd/.db) reports no data, and `scan` then creates a second
    368,640-byte database AT THE TYPO PATH, splitting the operator's data across
    two files with nothing naming either. `backup` already does this properly
    ("source DB missing at <path>"), which makes the inconsistency sharper.
    Naming it from the read path needs either new shared wording in
    _DB_NOT_FOUND_ERR or raising instead of returning None, and both change the
    contract of all 31 DB-backed commands -- wider than this resolver, so it is
    recorded rather than taken.

    Creation is unaffected and must stay that way: init_db() targets DB_PATH, so
    a command authorised to create still creates exactly where $BURNCTL_DB says,
    including a path that does not exist yet.

    The rule is keyed on DB_PATH actually BEING the override, not merely on the
    variable being set, so the tests that monkey-patch db.DB_PATH keep resolving
    against the path they patched in. The cost of that gate, accepted knowingly:
    when DB_PATH is reassigned after import, or $BURNCTL_DB is changed after
    import, the no-fallback rule does not apply and the old two-candidate loop
    runs. A test whose fixture DB silently failed to be created therefore reads
    the real database instead of failing. That is pre-existing behaviour, the
    exposure is test-only, and closing it would break the twenty-odd test files
    that reassign db.DB_PATH.
    """
    explicit = _explicit_db_path()
    if explicit is not None and DB_PATH == explicit:
        return explicit if os.path.exists(explicit) else None
    for path in (DB_PATH, _USER_DB_PATH):
        if os.path.exists(path):
            return path
    return None


def get_last_scan_recorded(conn):
    """Unix seconds of the most recent scan recorded IN THE DB, or None.

    scanner.get_last_scan_time() is a process global, so it is always 0 in a
    fresh CLI process. scan_state.last_scanned is the durable record, which is
    what a read-only command must report.
    """
    if not _table_exists(conn, "scan_state"):
        return None
    row = conn.execute("SELECT MAX(last_scanned) FROM scan_state").fetchone()
    return row[0] if row and row[0] else None


def get_conn():
    """Open existing burnctl DB; return None if not found.

    Mirrors canonical overhead_audit.py::load_db() pattern. Does NOT
    auto-create — that belongs in init_db(). Callers must handle None;
    see TD-13 for per-caller hardening status.
    """
    path = resolved_db_path()
    if path is not None:
        _reject_schema_less_before_opening(path)
        conn = _open_or_create(path)
        require_burnctl_schema(conn, path)
        return conn
    return None


def _column_exists(conn, table, column):
    cursor = conn.execute(f"PRAGMA table_info({table})")
    return any(row[1] == column for row in cursor.fetchall())


def _table_exists(conn, table):
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row[0] > 0


def init_db():
    conn = _open_or_create(DB_PATH)

    # Core tables
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            timestamp INTEGER,
            project TEXT,
            account TEXT,
            model TEXT,
            input_tokens INTEGER,
            output_tokens INTEGER,
            cache_read_tokens INTEGER,
            cache_creation_tokens INTEGER,
            cost_usd REAL,
            UNIQUE(session_id, timestamp, model)
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_timestamp ON sessions(timestamp);
        CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
        CREATE INDEX IF NOT EXISTS idx_sessions_account ON sessions(account);

        CREATE TABLE IF NOT EXISTS alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER,
            level TEXT,
            project TEXT,
            message TEXT,
            seen INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_alerts_created ON alerts(created_at);

        -- DEPRECATED: claude_ai_usage is superseded by claude_ai_snapshots
        -- (richer schema with 5h/7d utilization). Kept with CREATE IF NOT EXISTS
        -- so existing DBs don't break on open; scheduled for DROP in a future
        -- migration once no code path still reads it.
        -- TODO: remove in v5.x + add migration step that drops this table.
        CREATE TABLE IF NOT EXISTS claude_ai_usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_label TEXT,
            timestamp INTEGER,
            tokens_used INTEGER,
            tokens_limit INTEGER,
            window_pct REAL,
            window_start INTEGER,
            window_end INTEGER,
            status TEXT DEFAULT 'ok',
            raw_json TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_claude_ai_ts ON claude_ai_usage(timestamp);
        CREATE INDEX IF NOT EXISTS idx_claude_ai_account ON claude_ai_usage(account_label);
    """)

    # --- Schema migration: add new columns to sessions ---
    for col, typedef in [
        ("source_path", "TEXT"),
        ("compaction_detected", "INTEGER DEFAULT 0"),
        ("tokens_before_compact", "INTEGER"),
        ("tokens_after_compact", "INTEGER"),
        ("is_subagent", "INTEGER DEFAULT 0"),
        ("parent_session_id", "TEXT"),
        ("compact_count", "INTEGER DEFAULT 0"),
        ("subagent_count", "INTEGER DEFAULT 0"),
        ("compact_timing_pct", "REAL"),
        # v3.1 — tool classification (session-aggregate; same value on each turn row)
        ("tool_call_count", "INTEGER DEFAULT 0"),
        ("bash_count", "INTEGER DEFAULT 0"),
        ("read_count", "INTEGER DEFAULT 0"),
        ("write_count", "INTEGER DEFAULT 0"),
        ("grep_count", "INTEGER DEFAULT 0"),
        ("mcp_count", "INTEGER DEFAULT 0"),
        ("max_output_tokens", "INTEGER DEFAULT 0"),
        ("work_classification", "TEXT"),
        # v3.2 — sub-agent prompt quality (scoped/balanced/unbounded/unknown)
        ("prompt_quality", "TEXT"),
        # v4.2 — inferred project label for sessions that resolved to
        # UNKNOWN_PROJECT at ingest. Scanner peeks at the first tool calls
        # in the JSONL and pulls the top-level project-dir name from any
        # Read/Write path it finds. NULL when not inferrable.
        ("inferred_project", "TEXT"),
        # v5.0 — billed API request id (requestId, fallback message.id).
        # Claude Code writes one JSONL line per assistant content block, so
        # one billed request can appear as several lines; the unique partial
        # index below makes ingestion dedupe on (session_id, request_id).
        # NULL on rows ingested before this column existed or when the JSONL
        # carries neither field (no dedup possible — legacy behavior).
        ("request_id", "TEXT"),
        # v5.0 — repricing provenance. cost_usd used to be computed from
        # config.MODEL_PRICING, a three-family table with no source and no
        # date that had drifted to Claude 3-era rates; scanner.normalize_model
        # also discarded the model VERSION before the row was written, so an
        # Opus 4.8 session and an Opus 5 session were billed identically.
        #   cost_usd_legacy — the pre-reprice value, kept so any reprice is
        #                     reversible. NULL on rows never repriced.
        #   model_exact     — the full model ID recovered from the transcript
        #                     (`model` still holds the family key, because
        #                     every downstream query groups on it).
        #   cost_source     — how cost_usd was derived:
        #                     'transcript-exact'  exact model id in pricing.py
        #                     'transcript-fingerprint'
        #                     'family-approx'     the model string named a
        #                       family but no exact id; legacy family rate,
        #                       labelled so it is not read as exact
        #                     'unpriced'          cost_usd IS NULL: the string
        #                       named no family, so no figure exists. NULL is
        #                       the point -- an unknown cost is not zero.
        #                     'legacy-pricing-module-missing'
        #                     NULL                a row predating this column,
        #                       carrying the legacy family-rate estimate
        #                     NOTE: NULL cost_source and NULL cost_usd mean
        #                     different things. The first is an old row with a
        #                     number; the second is a row with no number.
        # See pricing.py for the rate table and its provenance.
        ("cost_usd_legacy", "REAL"),
        ("model_exact", "TEXT"),
        ("cost_source", "TEXT"),
    ]:
        if not _column_exists(conn, "sessions", col):
            conn.execute(f"ALTER TABLE sessions ADD COLUMN {col} {typedef}")

    # --- Additional indexes ---
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_model ON sessions(model)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_account_ts ON sessions(account, timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project_ts ON sessions(project, timestamp)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_account_project ON sessions(account, project)")
    # One billed request = one row. Partial so legacy NULL/'' rows are exempt.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_sid_request "
        "ON sessions(session_id, request_id) "
        "WHERE request_id IS NOT NULL AND request_id != ''"
    )

    # --- Scan state for incremental scanning ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS scan_state (
            file_path TEXT PRIMARY KEY,
            last_offset INTEGER DEFAULT 0,
            last_scanned INTEGER,
            lines_processed INTEGER DEFAULT 0
        );
    """)

    # --- One-time migration of old account values (gated) ---
    migrated = conn.execute("SELECT value FROM settings WHERE key = 'account_migration_done'").fetchone() if _table_exists(conn, "settings") else None
    if not migrated:
        conn.execute("UPDATE sessions SET account = 'personal_max' WHERE account = 'personal'")
        conn.execute("UPDATE sessions SET account = 'work_pro' WHERE account = 'work'")

    # --- Existing analytics tables ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS daily_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            account TEXT,
            project TEXT,
            total_tokens INTEGER,
            total_cost_usd REAL,
            cache_hit_rate REAL,
            session_count INTEGER,
            UNIQUE(date, account, project)
        );

        CREATE TABLE IF NOT EXISTS window_burns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT,
            window_start INTEGER,
            window_end INTEGER,
            tokens_used INTEGER,
            tokens_limit INTEGER,
            pct_used REAL,
            hit_limit INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_wb_account ON window_burns(account);
        CREATE INDEX IF NOT EXISTS idx_wb_start ON window_burns(window_start);

        CREATE TABLE IF NOT EXISTS insights (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER,
            account TEXT,
            project TEXT,
            insight_type TEXT,
            message TEXT,
            detail_json TEXT,
            dismissed INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_insights_created ON insights(created_at);
        CREATE INDEX IF NOT EXISTS idx_insights_account ON insights(account);
        CREATE INDEX IF NOT EXISTS idx_insights_type ON insights(insight_type);

        -- v4.5.0: baseline overhead snapshots (agents, skills, MCPs, CLAUDE.md)
        CREATE TABLE IF NOT EXISTS baseline_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            total_tokens INTEGER NOT NULL,
            sources_json TEXT NOT NULL,
            snapshot_date TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_baseline_date
            ON baseline_readings(snapshot_date);
    """)

    # --- Account management tables ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT UNIQUE,
            label TEXT,
            plan TEXT,
            monthly_cost_usd REAL,
            window_token_limit INTEGER,
            color TEXT,
            data_paths TEXT,
            active INTEGER DEFAULT 1,
            created_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS account_projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT,
            project_name TEXT,
            keywords TEXT,
            UNIQUE(account_id, project_name)
        );
    """)

    # --- Account daily budget column ---
    if not _column_exists(conn, "accounts", "daily_budget_usd"):
        conn.execute("ALTER TABLE accounts ADD COLUMN daily_budget_usd REAL DEFAULT 0")

    # --- Waste events (waste_patterns.py) ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS waste_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            project TEXT,
            account TEXT,
            pattern_type TEXT,
            severity TEXT,
            turn_count INTEGER,
            token_cost REAL,
            detected_at INTEGER,
            detail_json TEXT,
            UNIQUE(session_id, pattern_type)
        );
        CREATE INDEX IF NOT EXISTS idx_waste_project ON waste_events(project);
        CREATE INDEX IF NOT EXISTS idx_waste_detected ON waste_events(detected_at);
        CREATE INDEX IF NOT EXISTS idx_waste_pattern ON waste_events(pattern_type);
    """)

    # --- Fix tracker (fix_tracker.py) ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS fixes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at INTEGER,
            project TEXT,
            waste_pattern TEXT,
            title TEXT,
            fix_type TEXT,
            fix_detail TEXT,
            baseline_json TEXT,
            status TEXT DEFAULT 'applied'
        );
        CREATE INDEX IF NOT EXISTS idx_fixes_project ON fixes(project);
        CREATE INDEX IF NOT EXISTS idx_fixes_created ON fixes(created_at);

        CREATE TABLE IF NOT EXISTS fix_measurements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fix_id INTEGER REFERENCES fixes(id),
            measured_at INTEGER,
            metrics_json TEXT,
            delta_json TEXT,
            verdict TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_fm_fix ON fix_measurements(fix_id);
        CREATE INDEX IF NOT EXISTS idx_fm_measured ON fix_measurements(measured_at);
    """)

    # --- v2-F4 Phase 1: fixes table agentic-loop columns ---
    for col, typedef in [
        ("generated_by", "TEXT DEFAULT 'human'"),
        ("generation_prompt", "TEXT"),
        ("generation_response", "TEXT"),
        ("applied_to_path", "TEXT"),
        ("waste_event_id", "INTEGER"),
        # v4.1: flag fixes whose baseline was captured AFTER the fix
        # was applied (fix_tracker snapshot timing bug pre-v3.3). These
        # fixes cannot report a truthful before/after delta — scoreboard
        # should show "baseline N/A" instead of misleading numbers.
        ("baseline_corrupted", "INTEGER DEFAULT 0"),
        # v4.4: unix-epoch timestamp of the apply moment. Historically
        # added lazily by fix_apply._ensure_applied_at_column on first
        # `fix apply`; promoting to init_db so fresh DBs have the column
        # before the backfill migration below runs.
        ("applied_at", "INTEGER"),
    ]:
        if not _column_exists(conn, "fixes", col):
            conn.execute(f"ALTER TABLE fixes ADD COLUMN {col} {typedef}")

    # --- v4.4 migration: backfill applied_at for pre-10d755e fix rows ---
    # Fixes applied before the unified _finalize_apply (commit 10d755e) never
    # populated applied_at. Backfill from created_at so time-based grouping
    # (UX-3 Phase 2) has a usable field. Idempotent by the IS NULL guard —
    # second run is a 0-row no-op, no version marker needed.
    cur = conn.execute(
        "UPDATE fixes "
        "SET applied_at = created_at "
        "WHERE applied_at IS NULL "
        "  AND created_at IS NOT NULL "
        "  AND status IN ('measuring', 'applied', 'confirmed')"
    )
    if cur.rowcount > 0:
        import sys
        print(
            f"[burnctl] backfilled applied_at on {cur.rowcount} legacy fix row(s)",
            file=sys.stderr,
        )

    # --- compliance events (four-tier compaction, prompt-cache, ...) ---
    # Restored to init_db 2026-11-09. The table was being queried by cli.py
    # (cmd_realstory), fix_rules.py and server.py but created by nothing, so
    # every fresh install raised "OperationalError: no such table". It survived
    # because the maintainer DB has held it since before it was dropped from
    # here. Guarded by tests/test_fresh_db_tables.py.
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS compliance_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            detected_at INTEGER NOT NULL,
            session_id TEXT,
            project TEXT NOT NULL,
            pattern_id TEXT NOT NULL,
            severity TEXT NOT NULL,
            status TEXT NOT NULL,
            evidence TEXT,
            auto_fix_available INTEGER DEFAULT 0,
            hook_generated INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_compliance_project
            ON compliance_events(project, detected_at);
        CREATE INDEX IF NOT EXISTS idx_compliance_pattern
            ON compliance_events(pattern_id, status);
    """)

    # --- v2-F5: MCP warning queue (bidirectional MCP) ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS mcp_warnings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project TEXT NOT NULL,
            session_id TEXT,
            warning_type TEXT NOT NULL,
            message TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'amber',
            created_at INTEGER DEFAULT (strftime('%s','now')),
            acknowledged_at INTEGER,
            acknowledged_by TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_mcp_warnings_project
            ON mcp_warnings(project);
        CREATE INDEX IF NOT EXISTS idx_mcp_warnings_ack
            ON mcp_warnings(acknowledged_at);
    """)

    # --- v2 lifecycle events (compact, subagent_spawn) ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS lifecycle_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            project TEXT NOT NULL,
            event_type TEXT NOT NULL,
            timestamp INTEGER NOT NULL,
            context_pct_at_event REAL,
            event_metadata TEXT,
            created_at INTEGER DEFAULT (strftime('%s','now')),
            UNIQUE(session_id, event_type, timestamp)
        );
        CREATE INDEX IF NOT EXISTS idx_lifecycle_project ON lifecycle_events(project);
        CREATE INDEX IF NOT EXISTS idx_lifecycle_type ON lifecycle_events(event_type);
    """)

    # --- claude.ai browser tracking tables ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS claude_ai_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT UNIQUE,
            label TEXT,
            org_id TEXT,
            session_key TEXT,
            plan TEXT,
            status TEXT DEFAULT 'unconfigured',
            last_polled INTEGER,
            last_error TEXT,
            created_at INTEGER,
            updated_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS claude_ai_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT,
            polled_at INTEGER,
            window_start INTEGER,
            window_end INTEGER,
            tokens_used INTEGER,
            tokens_limit INTEGER,
            messages_used INTEGER,
            messages_limit INTEGER,
            pct_used REAL,
            plan TEXT,
            raw_response TEXT,
            UNIQUE(account_id, polled_at)
        );
        CREATE INDEX IF NOT EXISTS idx_cas_account ON claude_ai_snapshots(account_id);
        CREATE INDEX IF NOT EXISTS idx_cas_polled ON claude_ai_snapshots(polled_at);

        -- Browser chat-title tracking (v4.4.0). Populated by a Mac-side
        -- collector that reads history.sqlite from
        -- Chrome/Vivaldi and POSTs to /api/browser-chats. One row per
        -- claude.ai chat UUID. Duration is first-to-last page visit —
        -- an under-estimate, honest limitation (no per-message timing).
        CREATE TABLE IF NOT EXISTS browser_chat_sessions (
            chat_uuid TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            account TEXT NOT NULL,
            browser TEXT NOT NULL,
            first_visit INTEGER NOT NULL,
            last_visit INTEGER NOT NULL,
            duration_min INTEGER NOT NULL,
            page_visits INTEGER NOT NULL DEFAULT 1,
            pushed_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            cost_est_usd REAL
        );
        CREATE INDEX IF NOT EXISTS idx_bcs_account ON browser_chat_sessions(account);
        CREATE INDEX IF NOT EXISTS idx_bcs_first_visit ON browser_chat_sessions(first_visit);
    """)

    # --- Migration: add mac_sync_mode column ---
    if not _column_exists(conn, "claude_ai_accounts", "mac_sync_mode"):
        conn.execute("ALTER TABLE claude_ai_accounts ADD COLUMN mac_sync_mode INTEGER DEFAULT 0")

    # --- Migration: add utilization columns to claude_ai_snapshots ---
    for col, typedef in [
        ("five_hour_utilization", "REAL DEFAULT 0"),
        ("seven_day_utilization", "REAL DEFAULT 0"),
        ("extra_credits_used", "REAL DEFAULT 0"),
        ("extra_credits_limit", "REAL DEFAULT 0"),
    ]:
        if not _column_exists(conn, "claude_ai_snapshots", col):
            conn.execute(f"ALTER TABLE claude_ai_snapshots ADD COLUMN {col} {typedef}")

    # ─── v5.0 — Chrome-extension ingest architecture (Session 1) ───
    conn.executescript("""
        -- Per-extension auth credential. Raw token shown once at /connect;
        -- only sha256(token) stored here. revoked_at NULL = active.
        CREATE TABLE IF NOT EXISTS extension_connections (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            token_hash       TEXT UNIQUE NOT NULL,
            connection_label TEXT,
            created_at       INTEGER NOT NULL,
            last_seen_at     INTEGER,
            revoked_at       INTEGER
        );

        -- One row per claude.ai message sample pushed by the extension.
        -- account_id nullable: auto-attached when account_email maps to a
        -- known account (via account_emails), else NULL until reconciled.
        -- message_uuid gives idempotent batch insert (ON CONFLICT DO NOTHING).
        CREATE TABLE IF NOT EXISTS browser_samples (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            connection_id   INTEGER REFERENCES extension_connections(id),
            message_uuid    TEXT UNIQUE,
            chat_uuid       TEXT NOT NULL,
            account_email   TEXT,
            account_id      TEXT,
            user_override_account_id TEXT,
            role            TEXT,
            model           TEXT,
            input_chars     INTEGER DEFAULT 0,
            output_chars    INTEGER DEFAULT 0,
            cost_usd        REAL,
            timestamp       INTEGER NOT NULL,
            date_local      TEXT NOT NULL,
            received_at     INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_bs_account   ON browser_samples(account_id);
        CREATE INDEX IF NOT EXISTS idx_bs_email     ON browser_samples(account_email);
        CREATE INDEX IF NOT EXISTS idx_bs_chat_date ON browser_samples(chat_uuid, date_local);
        CREATE INDEX IF NOT EXISTS idx_bs_conn      ON browser_samples(connection_id);
        CREATE INDEX IF NOT EXISTS idx_bs_date      ON browser_samples(date_local);

        -- Nightly rollup target. One row per (chat_uuid, date_local).
        -- account_id = effective account after override propagation.
        CREATE TABLE IF NOT EXISTS browser_chat_daily (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            date_local    TEXT NOT NULL,
            chat_uuid     TEXT NOT NULL,
            account_id    TEXT,
            account_email TEXT,
            sample_count  INTEGER DEFAULT 0,
            input_chars   INTEGER DEFAULT 0,
            output_chars  INTEGER DEFAULT 0,
            cost_usd      REAL,
            first_ts      INTEGER,
            last_ts       INTEGER,
            model         TEXT,
            rolled_up_at  INTEGER NOT NULL,
            UNIQUE(chat_uuid, date_local)
        );
        CREATE INDEX IF NOT EXISTS idx_bcd_account_date ON browser_chat_daily(account_id, date_local);
        CREATE INDEX IF NOT EXISTS idx_bcd_date         ON browser_chat_daily(date_local);

        -- email→account mapping. Many emails per account (personal + work
        -- aliases). Reconcile 'merge' inserts a row here; auto-attach reads it.
        CREATE TABLE IF NOT EXISTS account_emails (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id  TEXT NOT NULL,
            email       TEXT UNIQUE NOT NULL,
            is_primary  INTEGER DEFAULT 0,
            created_at  INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ae_account ON account_emails(account_id);

        -- account_emails the user chose to ignore during reconciliation,
        -- so they stop surfacing in the unreconciled banner.
        CREATE TABLE IF NOT EXISTS account_ignore_list (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            account_email TEXT UNIQUE NOT NULL,
            reason        TEXT,
            created_at    INTEGER NOT NULL
        );
    """)

    # --- v5.0 migration: new columns on accounts (coexist with label/active) ---
    for col, typedef in [
        ("source",        "TEXT DEFAULT 'manual'"),  # manual|config|reconciled|auto
        ("auto_tag",      "INTEGER DEFAULT 0"),       # auto-attach future samples by email
        ("display_label", "TEXT"),                    # friendly name (alongside `label`)
        ("archived_at",   "INTEGER"),                 # soft-delete ts (alongside `active`)
    ]:
        if not _column_exists(conn, "accounts", col):
            conn.execute(f"ALTER TABLE accounts ADD COLUMN {col} {typedef}")

    # --- Settings table ---
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT,
            updated_at INTEGER
        );
    """)
    # BUG-005 migration: existing DBs created before updated_at was added
    if not _column_exists(conn, "settings", "updated_at"):
        conn.execute("ALTER TABLE settings ADD COLUMN updated_at INTEGER")
    # Seed sync_token if missing
    row = conn.execute("SELECT value FROM settings WHERE key = 'sync_token'").fetchone()
    if not row:
        import secrets
        token = secrets.token_hex(32)
        conn.execute("INSERT INTO settings (key, value) VALUES ('sync_token', ?)", (token,))

    # Seed dashboard_key if missing (required for all write endpoints)
    row = conn.execute("SELECT value FROM settings WHERE key = 'dashboard_key'").fetchone()
    if not row:
        import secrets
        key = secrets.token_hex(16)
        conn.execute("INSERT INTO settings (key, value) VALUES ('dashboard_key', ?)", (key,))

    # v2-F4 Phase 1: seed agentic-loop settings (never overwrite existing).
    # Multi-provider support: fix_provider picks one of anthropic/bedrock/
    # openrouter — all three run Anthropic models.
    for _k, _v in (
        ("fix_provider", "anthropic"),
        ("anthropic_api_key", ""),
        ("aws_region", "us-east-1"),
        ("openrouter_api_key", ""),
        ("openrouter_model", "anthropic/claude-sonnet-4-5"),
        ("fix_autogen_enabled", "0"),
        ("fix_autogen_model", "claude-sonnet-4-5"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            (_k, _v),
        )

    # v2.0.1 migration: the legacy openai_compat provider was removed.
    # Users who configured OpenRouter via the old openai_compat path get
    # migrated cleanly; anyone pointing at Groq/Azure/Ollama gets a reset
    # with a console warning to re-run the wizard.
    legacy = conn.execute(
        "SELECT value FROM settings WHERE key = 'fix_provider'"
    ).fetchone()
    if legacy and legacy["value"] == "openai_compat":
        url_row = conn.execute(
            "SELECT value FROM settings WHERE key = 'openai_compat_url'"
        ).fetchone()
        key_row = conn.execute(
            "SELECT value FROM settings WHERE key = 'openai_compat_key'"
        ).fetchone()
        model_row = conn.execute(
            "SELECT value FROM settings WHERE key = 'openai_compat_model'"
        ).fetchone()
        url = (url_row["value"] if url_row else "") or ""
        api_key = (key_row["value"] if key_row else "") or ""
        model = (model_row["value"] if model_row else "") or ""
        if "openrouter.ai" in url.lower() and api_key:
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = 'fix_provider'",
                ("openrouter",),
            )
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = 'openrouter_api_key'",
                (api_key,),
            )
            if model:
                conn.execute(
                    "UPDATE settings SET value = ? WHERE key = 'openrouter_model'",
                    (model,),
                )
            print(
                "  [burnctl] Migrated openai_compat → openrouter (URL matched openrouter.ai).",
                flush=True,
            )
        else:
            conn.execute(
                "UPDATE settings SET value = '' WHERE key = 'fix_provider'"
            )
            print(
                "  [burnctl] v2.0.1 removed the generic OpenAI-compatible provider. "
                "Non-Anthropic endpoints (Groq/Azure/Ollama) are no longer supported.\n"
                "  Run: burnctl keys --set-provider  to pick Anthropic / Bedrock / OpenRouter.",
                flush=True,
            )

    # Mark one-time account migration as done
    conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('account_migration_done', '1')")

    # --- Seed from config.py if accounts table is empty ---
    count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    if count == 0:
        _seed_from_config(conn)

    # --- Seed claude_ai_accounts for each active account if not present ---
    active_accounts = conn.execute("SELECT account_id, label, plan FROM accounts WHERE active = 1").fetchall()
    for a in active_accounts:
        exists = conn.execute("SELECT id FROM claude_ai_accounts WHERE account_id = ?", (a["account_id"],)).fetchone()
        if not exists:
            conn.execute(
                # v5: session_key seeded as NULL — it is never populated.
                """INSERT OR IGNORE INTO claude_ai_accounts
                   (account_id, label, org_id, session_key, plan, status, created_at, updated_at)
                   VALUES (?, ?, '', NULL, ?, 'unconfigured', ?, ?)""",
                (a["account_id"], a["label"], a["plan"], int(time.time()), int(time.time())),
            )

    # v5 clean architecture: wipe any legacy session credential out of the
    # claude_ai_accounts.session_key column. STATE-3 atomic write with a
    # read-back assert. Idempotent (no-op once all rows are NULL).
    _migrate_wipe_session_keys(conn)

    conn.commit()
    conn.close()
    _lock_db_file()


def _migrate_wipe_session_keys(conn):
    """ADD-only wipe: NULL out any value ever stored in
    claude_ai_accounts.session_key, then read back and assert the column is
    fully empty. The column itself is preserved (no destructive migration);
    it is simply left permanently NULL under the v5 architecture, which no
    longer reads, stores, transmits, or replays any session credential.

    Returns the number of rows wiped on this run (0 when already clean).
    """
    cur = conn.execute(
        "UPDATE claude_ai_accounts SET session_key = NULL "
        "WHERE session_key IS NOT NULL"
    )
    wiped = cur.rowcount
    conn.commit()
    # Read-back assert — the write must have left zero populated rows.
    remaining = conn.execute(
        "SELECT COUNT(*) FROM claude_ai_accounts WHERE session_key IS NOT NULL"
    ).fetchone()[0]
    if remaining != 0:
        raise RuntimeError(
            f"session_key wipe failed: {remaining} row(s) still populated"
        )
    if wiped:
        print(f"[db] v5 migration: wiped session_key on {wiped} account row(s)",
              file=sys.stderr)
    return wiped


def _seed_from_config(conn):
    """Migrate ACCOUNTS and PROJECT_MAP from config.py into DB tables."""
    from config import ACCOUNTS as CFG_ACCOUNTS, PROJECT_MAP as CFG_PROJECTS
    now = int(time.time())

    for acct_id, acct in CFG_ACCOUNTS.items():
        data_paths_json = json.dumps(acct.get("data_paths", []))
        conn.execute(
            """INSERT OR IGNORE INTO accounts
               (account_id, label, plan, monthly_cost_usd, window_token_limit, color, data_paths, active, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (acct_id, acct["label"], acct.get("plan", acct.get("type", "max")),
             acct.get("monthly_cost_usd", 0), acct.get("window_token_limit", 1_000_000),
             acct.get("color", "teal"), data_paths_json, now),
        )

    for proj_name, info in CFG_PROJECTS.items():
        keywords_json = json.dumps(info.get("keywords", []))
        conn.execute(
            "INSERT OR IGNORE INTO account_projects (account_id, project_name, keywords) VALUES (?, ?, ?)",
            (info["account"], proj_name, keywords_json),
        )


def sync_project_map_from_config(conn):
    """UPSERT config.PROJECT_MAP into account_projects so keyword edits in
    config.py actually take effect on next scan/reprocess. Adds new projects
    and updates keyword lists on existing ones."""
    from config import PROJECT_MAP as CFG_PROJECTS
    for proj_name, info in CFG_PROJECTS.items():
        keywords_json = json.dumps(info.get("keywords", []))
        conn.execute(
            "INSERT INTO account_projects (account_id, project_name, keywords) VALUES (?, ?, ?) "
            "ON CONFLICT(account_id, project_name) DO UPDATE SET keywords=excluded.keywords",
            (info["account"], proj_name, keywords_json),
        )
    conn.commit()


# ── Account config from DB (source of truth) ──

def get_accounts_config(conn=None):
    """Return accounts dict in same shape as config.ACCOUNTS, from DB.
    Falls back to config.py if DB has no active accounts."""
    should_close = False
    if conn is None:
        conn = get_conn()
        should_close = True

    rows = conn.execute("SELECT * FROM accounts WHERE active = 1").fetchall()
    if should_close:
        conn.close()

    if not rows:
        from config import ACCOUNTS
        return dict(ACCOUNTS)

    result = {}
    for r in rows:
        paths = []
        try:
            paths = json.loads(r["data_paths"]) if r["data_paths"] else []
        except (json.JSONDecodeError, TypeError):
            pass
        # Expand ~ in paths
        paths = [os.path.expanduser(p) for p in paths]

        try:
            budget = r["daily_budget_usd"] or 0
        except (IndexError, KeyError):
            budget = 0
        result[r["account_id"]] = {
            "label": r["label"],
            "type": r["plan"],
            "plan": r["plan"],
            "monthly_cost_usd": r["monthly_cost_usd"] or 0,
            "window_token_limit": r["window_token_limit"] if r["window_token_limit"] is not None else 1_000_000,
            "color": r["color"] or "teal",
            "data_paths": paths,
            "daily_budget_usd": budget,
        }
    return result


def get_project_map_config(conn=None):
    """Return project map dict in same shape as config.PROJECT_MAP, from DB."""
    should_close = False
    if conn is None:
        conn = get_conn()
        should_close = True

    rows = conn.execute("SELECT * FROM account_projects").fetchall()
    if should_close:
        conn.close()

    if not rows:
        from config import PROJECT_MAP
        return _overlay_user_projects(dict(PROJECT_MAP))

    result = {}
    for r in rows:
        keywords = []
        try:
            keywords = json.loads(r["keywords"]) if r["keywords"] else []
        except (json.JSONDecodeError, TypeError):
            pass
        result[r["project_name"]] = {
            "keywords": keywords,
            "account": r["account_id"],
        }
    return _overlay_user_projects(result)


# ── User project map (~/.burnctl/projects.json) ──
#
# config.PROJECT_MAP lives inside the installed package: an upgrade replaces
# it, and nobody who installed from npm should be editing it. This file is the
# supported way to name projects. It is read on every call, never written
# here, and never copied into account_projects -- deleting the file undoes it.

_DEFAULT_PROJECT_ACCOUNT = "personal_max"   # scanner.resolve_project's fallback
_warned_user_projects = set()


def user_projects_path():
    """$BURNCTL_PROJECTS if set, else ~/.burnctl/projects.json."""
    env = (os.environ.get("BURNCTL_PROJECTS") or "").strip()
    if env:
        return os.path.expanduser(env)
    return os.path.join(_user_home(), ".burnctl", "projects.json")


def _warn_user_projects(path, reason, what="ignoring"):
    """One line on stderr, once per process per (file, reason)."""
    if (path, reason) in _warned_user_projects:
        return
    _warned_user_projects.add((path, reason))
    print(f"burnctl: {what} {path}: {reason}", file=sys.stderr)


def load_user_projects():
    """The user's keyword map as [(keyword, project_name, account_or_None)],
    in file order. [] when the file is absent or cannot be used.

    The file is one JSON object. Each key is a keyword -- a substring of the
    transcript's folder path, matched case-insensitively -- and each value is
    the project name, or {"name": ..., "account": ...} to set the account as
    well. Keys starting with "_" are notes and are skipped.

    A scan must not stop because this file is wrong, so anything the JSON
    parser can raise on it -- including RecursionError on absurd nesting -- is
    reported and the file ignored. A leading UTF-8 byte-order mark, which
    Windows editors add, is accepted.
    """
    path = user_projects_path()
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return []
    except (OSError, ValueError, RecursionError) as e:
        _warn_user_projects(
            path, f"cannot read it as JSON ({type(e).__name__}: {e})"[:300])
        return []
    if not isinstance(data, dict):
        _warn_user_projects(path, "expected a JSON object of keyword: name")
        return []
    entries = []
    for key, value in data.items():
        if not isinstance(key, str) or key.startswith("_"):
            continue
        keyword = key.strip().lower()
        account = None
        if isinstance(value, dict):
            account = value.get("account")
            value = value.get("name")
            if not (isinstance(account, str) and account.strip()):
                account = None
        if not keyword or not isinstance(value, str) or not value.strip():
            _warn_user_projects(
                path, f"{key!r} needs a keyword and a project name; "
                      "the other entries are used", what="skipping one entry in")
            continue
        entries.append((keyword, value.strip(), account))
    return entries


def _overlay_user_projects(project_map):
    """`project_map` with the user's file merged over it.

    scanner.resolve_project returns the first project, in dict order, that
    has a matching keyword. The user's projects therefore go first, in the
    order they first appear in the file, and the built-in projects the file
    does not name follow in their own order. A user keyword for a project the
    built-in map already has is added to that project, which keeps its account
    unless the entry names one -- and which therefore moves to the front with
    all of its built-in keywords, ahead of built-in projects it used to follow.

    Not checked: that a named account exists. An entry without one gets the
    built-in project's account, else "personal_max", which is also what
    scanner.resolve_project gives an unmatched folder.
    """
    entries = load_user_projects()
    if not entries:
        return project_map
    merged = {}
    for keyword, name, account in entries:
        info = merged.get(name)
        if info is None:
            builtin = project_map.get(name) or {}
            info = merged[name] = {
                "keywords": [],
                "account": builtin.get("account") or _DEFAULT_PROJECT_ACCOUNT,
            }
        if account:
            info["account"] = account
        if keyword not in info["keywords"]:
            info["keywords"].append(keyword)
    for name, info in project_map.items():
        if name in merged:
            merged[name]["keywords"] += [
                k for k in info.get("keywords", [])
                if k not in merged[name]["keywords"]]
        else:
            merged[name] = info
    return merged


# ── Account CRUD ──

def validate_account_id(account_id):
    """Validate account_id slug: lowercase, underscores only, max 32 chars."""
    if not account_id:
        return False, "account_id is required"
    if len(account_id) > 32:
        return False, "account_id must be <= 32 characters"
    if not re.match(r'^[a-z][a-z0-9_]*$', account_id):
        return False, "account_id must be lowercase letters, numbers, underscores; start with letter"
    return True, ""


def _validate_data_paths(data_paths):
    """Validate every entry in data_paths. Each must:
      - exist and be a directory
      - resolve (after realpath) within the user's home OR /root (VPS case)
      - not be a symlink escaping the home tree
    Returns (ok, err_msg)."""
    if not isinstance(data_paths, list):
        return False, "data_paths must be a list"
    home = os.path.realpath(os.path.expanduser("~"))
    allowed_roots = [home, "/root"]
    for p in data_paths:
        if not isinstance(p, str) or not p.strip():
            return False, "each data_path must be a non-empty string"
        expanded = os.path.expanduser(p)
        if not os.path.isdir(expanded):
            return False, f"data_path does not exist or is not a directory: {p}"
        real = os.path.realpath(expanded)
        if not any(real == root or real.startswith(root + os.sep) for root in allowed_roots):
            return False, f"data_path escapes allowed roots (home/root): {p}"
    return True, ""


def create_account(conn, data):
    """Create a new account. Returns (success, error_msg)."""
    account_id = data.get("account_id", "")
    valid, err = validate_account_id(account_id)
    if not valid:
        return False, err

    # Check uniqueness
    existing = conn.execute("SELECT id FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
    if existing:
        return False, f"account_id '{account_id}' already exists"

    data_paths = data.get("data_paths", [])
    if not data_paths:
        return False, "at least one data_path is required"
    valid, err = _validate_data_paths(data_paths)
    if not valid:
        return False, err

    label = data.get("label", "")
    if not label:
        return False, "label is required"

    conn.execute(
        """INSERT INTO accounts
           (account_id, label, plan, monthly_cost_usd, window_token_limit, color, data_paths, active, created_at, daily_budget_usd)
           VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
        (account_id, label, data.get("plan", "max"),
         data.get("monthly_cost_usd", 0), data.get("window_token_limit", 1_000_000),
         data.get("color", "teal"), json.dumps(data_paths), int(time.time()),
         float(data.get("daily_budget_usd", 0) or 0)),
    )
    conn.commit()
    return True, ""


def update_account(conn, account_id, data):
    """Update an existing account. Returns (success, error_msg)."""
    existing = conn.execute("SELECT id FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
    if not existing:
        return False, f"account '{account_id}' not found"

    updates = []
    params = []
    for field in ("label", "plan", "monthly_cost_usd", "window_token_limit", "color", "daily_budget_usd"):
        if field in data:
            updates.append(f"{field} = ?")
            params.append(data[field])
    if "data_paths" in data:
        valid, err = _validate_data_paths(data["data_paths"])
        if not valid:
            return False, err
        updates.append("data_paths = ?")
        params.append(json.dumps(data["data_paths"]))

    if not updates:
        return True, ""

    params.append(account_id)
    conn.execute(f"UPDATE accounts SET {', '.join(updates)} WHERE account_id = ?", params)
    conn.commit()
    return True, ""


def delete_account(conn, account_id):
    """Soft delete (active=0). Returns (success, error_msg)."""
    existing = conn.execute("SELECT id FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
    if not existing:
        return False, f"account '{account_id}' not found"
    conn.execute("UPDATE accounts SET active = 0 WHERE account_id = ?", (account_id,))
    conn.commit()
    return True, ""


def get_all_accounts(conn):
    """Get all active accounts with their projects."""
    accounts = conn.execute("SELECT * FROM accounts WHERE active = 1 ORDER BY created_at").fetchall()
    result = []
    for a in accounts:
        paths = []
        try:
            paths = json.loads(a["data_paths"]) if a["data_paths"] else []
        except (json.JSONDecodeError, TypeError):
            pass

        projects = conn.execute(
            "SELECT * FROM account_projects WHERE account_id = ?", (a["account_id"],)
        ).fetchall()
        proj_list = []
        for p in projects:
            kw = []
            try:
                kw = json.loads(p["keywords"]) if p["keywords"] else []
            except (json.JSONDecodeError, TypeError):
                pass
            proj_list.append({"project_name": p["project_name"], "keywords": kw})

        try:
            budget = a["daily_budget_usd"] or 0
        except (IndexError, KeyError):
            budget = 0
        result.append({
            "account_id": a["account_id"],
            "label": a["label"],
            "plan": a["plan"],
            "monthly_cost_usd": a["monthly_cost_usd"],
            "window_token_limit": a["window_token_limit"],
            "color": a["color"],
            "data_paths": paths,
            "active": a["active"],
            "created_at": a["created_at"],
            "daily_budget_usd": budget,
            "projects": proj_list,
        })
    return result


def get_account_projects(conn, account_id):
    """Get projects for a specific account."""
    rows = conn.execute(
        "SELECT * FROM account_projects WHERE account_id = ?", (account_id,)
    ).fetchall()
    result = []
    for r in rows:
        kw = []
        try:
            kw = json.loads(r["keywords"]) if r["keywords"] else []
        except (json.JSONDecodeError, TypeError):
            pass
        result.append({"project_name": r["project_name"], "keywords": kw})
    return result


def add_account_project(conn, account_id, project_name, keywords):
    """Add a project to an account. Returns (success, error_msg)."""
    if not project_name:
        return False, "project_name is required"
    try:
        conn.execute(
            "INSERT INTO account_projects (account_id, project_name, keywords) VALUES (?, ?, ?)",
            (account_id, project_name, json.dumps(keywords)),
        )
        conn.commit()
        return True, ""
    except sqlite3.IntegrityError:
        return False, f"project '{project_name}' already exists for account '{account_id}'"


def remove_account_project(conn, account_id, project_name):
    """Remove a project from an account. Returns (success, error_msg)."""
    cursor = conn.execute(
        "DELETE FROM account_projects WHERE account_id = ? AND project_name = ?",
        (account_id, project_name),
    )
    conn.commit()
    if cursor.rowcount == 0:
        return False, f"project '{project_name}' not found for account '{account_id}'"
    return True, ""


# ── Session CRUD (unchanged) ──

def insert_session(conn, row):
    try:
        conn.execute(
            """INSERT OR IGNORE INTO sessions
               (session_id, timestamp, project, account, model,
                input_tokens, output_tokens, cache_read_tokens,
                cache_creation_tokens, cost_usd, source_path,
                compaction_detected, tokens_before_compact, tokens_after_compact,
                is_subagent, parent_session_id, inferred_project, request_id,
                model_exact, cost_source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                row["session_id"], row["timestamp"], row["project"],
                row["account"], row["model"], row["input_tokens"],
                row["output_tokens"], row["cache_read_tokens"],
                row["cache_creation_tokens"], row["cost_usd"],
                row.get("source_path", ""),
                row.get("compaction_detected", 0),
                row.get("tokens_before_compact"),
                row.get("tokens_after_compact"),
                row.get("is_subagent", 0),
                row.get("parent_session_id"),
                row.get("inferred_project"),
                row.get("request_id"),
                row.get("model_exact"),
                row.get("cost_source"),
            ),
        )
        return conn.total_changes > 0
    except sqlite3.Error:
        return False


def insert_waste_event(conn, session_id, project, account, pattern_type, severity,
                       turn_count, token_cost, detail=None):
    """UPSERT a waste_events row. Idempotent on (session_id, pattern_type).

    token_cost is the pattern's ATTRIBUTED WASTED cost in USD — always <= the
    session's total cost_usd, never the full session cost (storing the full
    cost made summed "savings" exceed real spend — 2026-07-17 bug). Callers
    compute the attribution; see waste_patterns.detect_all.
    """
    import time as _t
    conn.execute(
        """INSERT INTO waste_events
           (session_id, project, account, pattern_type, severity,
            turn_count, token_cost, detected_at, detail_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(session_id, pattern_type) DO UPDATE SET
             severity=excluded.severity,
             turn_count=excluded.turn_count,
             token_cost=excluded.token_cost,
             detected_at=excluded.detected_at,
             detail_json=excluded.detail_json""",
        (session_id, project, account, pattern_type, severity,
         turn_count, token_cost, int(_t.time()), json.dumps(detail or {})),
    )


def clear_waste_events(conn):
    conn.execute("DELETE FROM waste_events")


def get_waste_events_by_project(conn, days=7):
    since = int(time.time()) - (days * 86400)
    rows = conn.execute(
        "SELECT * FROM waste_events WHERE detected_at >= ?",
        (since,),
    ).fetchall()
    return [dict(r) for r in rows]


def detect_subagent_file_redundancy(conn, project=None, days=30):
    """Find files read by multiple sub-agents under the same parent session.

    Returns a list of verified redundancy cases only — no inference, no
    extrapolation. Each element:
        {
          parent_session_id: str,
          project: str,
          redundant_file: str,        # basename only
          subagent_count: int,        # sub-agents that read it
          total_reads: int,           # summed across those sub-agents
          evidence_session_ids: list  # proof source session_ids
        }

    CURRENT DATA LIMITATION (documented, not hidden):
      Sub-agent JSONL files write the parent's UUID into their own
      sessionId field (see scanner._parse_subagent_info docstring).
      Consequently waste_events keyed by session_id collapse all sub-
      agents under one parent into a single row-set — we cannot tell
      which sub-agent triggered which waste event.

      Until session_id is switched to the agent-<hash> identifier
      (deferred design per MEMORY.md), this function typically returns
      an empty list even when disk has multiple sub-agent JSONLs under
      the same parent. The function is correct; the data shape limits
      what it can prove.

      Verified today: 0 cases. See `.dev-cdc/BUG_HUNT_V3_20260418.md`
      and the v3.2 pre-flight audit for the full reasoning.
    """
    import json as _json
    since = int(time.time()) - (days * 86400)

    # Step 1: distinct (session_id, source_path) pairs for sub-agents,
    # grouped by parent_session_id. Filter by project if requested.
    sql = (
        "SELECT DISTINCT session_id, parent_session_id, project, source_path "
        "FROM sessions "
        "WHERE is_subagent=1 "
        "  AND parent_session_id IS NOT NULL "
        "  AND timestamp > ? "
    )
    params = [since]
    if project:
        sql += " AND project = ? "
        params.append(project)

    sa_rows = conn.execute(sql, params).fetchall()
    if not sa_rows:
        return []

    # Step 2: for each distinct sub-agent session_id, extract file reads
    # from waste_events.detail_json. One detail_json per
    # (session_id, pattern_type='repeated_reads') — union into a set.
    session_files = {}  # session_id -> {'files': {fname: reads}, 'parent': str, 'project': str}
    for r in sa_rows:
        waste = conn.execute(
            "SELECT detail_json FROM waste_events "
            "WHERE session_id=? AND pattern_type='repeated_reads'",
            (r["session_id"],),
        ).fetchall()
        files = {}
        for w in waste:
            if not w["detail_json"]:
                continue
            try:
                detail = _json.loads(w["detail_json"])
            except (ValueError, TypeError):
                continue
            for f in detail.get("files", []):
                fname = (f.get("path") or "").split("/")[-1]
                if not fname:
                    continue
                files[fname] = files.get(fname, 0) + (f.get("reads") or 1)
        if files:
            session_files[r["session_id"]] = {
                "files": files,
                "parent": r["parent_session_id"],
                "project": r["project"],
            }

    # Step 3: group by parent; find files present in 2+ sub-agents
    parent_groups = {}
    for sid, data in session_files.items():
        parent_groups.setdefault(data["parent"], []).append((sid, data))

    results = []
    for parent, children in parent_groups.items():
        if len(children) < 2:
            continue
        file_presence = {}  # fname -> [(session_id, reads), ...]
        for sid, data in children:
            for fname, reads in data["files"].items():
                file_presence.setdefault(fname, []).append((sid, reads))
        for fname, appearances in file_presence.items():
            if len(appearances) >= 2:
                results.append({
                    "parent_session_id": parent,
                    "project": children[0][1]["project"],
                    "redundant_file": fname,
                    "subagent_count": len(appearances),
                    "total_reads": sum(r for _, r in appearances),
                    "evidence_session_ids": [s for s, _ in appearances],
                })
    return results


def get_lifecycle_events(conn, project=None, days=30):
    since = int(time.time()) - (days * 86400)
    sql = ("SELECT session_id, project, event_type, timestamp, "
           "context_pct_at_event, event_metadata, created_at "
           "FROM lifecycle_events WHERE timestamp >= ?")
    params = [since]
    if project:
        sql += " AND project = ?"
        params.append(project)
    sql += " ORDER BY timestamp DESC"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def insert_lifecycle_event(conn, session_id, project, event_type, timestamp,
                           context_pct, metadata_json):
    """INSERT OR IGNORE a lifecycle event. UNIQUE constraint dedups.
    Returns True if a new row was inserted."""
    cur = conn.execute(
        """INSERT OR IGNORE INTO lifecycle_events
           (session_id, project, event_type, timestamp, context_pct_at_event, event_metadata)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (session_id, project, event_type, int(timestamp), context_pct, metadata_json),
    )
    return cur.rowcount > 0


# ── v2-F5: MCP warning queue helpers ──

def insert_mcp_warning(conn, project, session_id, warning_type, message,
                       severity="amber"):
    """Insert a new MCP warning. Caller is responsible for dedup — see
    the 6-hour window enforced by scanner.generate_mcp_warnings."""
    conn.execute(
        "INSERT INTO mcp_warnings "
        "(project, session_id, warning_type, message, severity, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (project, session_id, warning_type, message, severity, int(time.time())),
    )
    conn.commit()


def get_pending_warnings(conn, project=None):
    """Return unacknowledged warnings (most-recent first), optionally
    filtered by project."""
    sql = "SELECT * FROM mcp_warnings WHERE acknowledged_at IS NULL"
    params = []
    if project:
        sql += " AND project = ?"
        params.append(project)
    sql += " ORDER BY created_at DESC"
    rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def acknowledge_warning(conn, warning_id, acknowledged_by="claude_code"):
    """Mark a warning acknowledged. No-op if already acknowledged."""
    conn.execute(
        "UPDATE mcp_warnings "
        "SET acknowledged_at = ?, acknowledged_by = ? "
        "WHERE id = ? AND acknowledged_at IS NULL",
        (int(time.time()), acknowledged_by, warning_id),
    )
    conn.commit()


def update_account_daily_budget(conn, account_id, budget_usd):
    conn.execute(
        "UPDATE accounts SET daily_budget_usd=? WHERE account_id=?",
        (float(budget_usd or 0), account_id),
    )
    conn.commit()


# ── Fix tracker CRUD ─────────────────────────────────────────────

def insert_fix(conn, project, waste_pattern, title, fix_type, fix_detail, baseline_json):
    cursor = conn.execute(
        """INSERT INTO fixes
           (created_at, project, waste_pattern, title, fix_type,
            fix_detail, baseline_json, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'applied')""",
        (int(time.time()), project, waste_pattern, title, fix_type,
         fix_detail, json.dumps(baseline_json)),
    )
    conn.commit()
    return cursor.lastrowid


def get_fix(conn, fix_id):
    row = conn.execute("SELECT * FROM fixes WHERE id = ?", (fix_id,)).fetchone()
    return dict(row) if row else None


def get_all_fixes(conn):
    """Return every fix row ordered most-recent first."""
    rows = conn.execute("SELECT * FROM fixes ORDER BY created_at DESC").fetchall()
    return [dict(r) for r in rows]


def update_fix_status(conn, fix_id, status):
    conn.execute("UPDATE fixes SET status = ? WHERE id = ?", (status, fix_id))
    conn.commit()


def insert_fix_measurement(conn, fix_id, metrics_json, delta_json, verdict):
    cursor = conn.execute(
        """INSERT INTO fix_measurements
           (fix_id, measured_at, metrics_json, delta_json, verdict)
           VALUES (?, ?, ?, ?, ?)""",
        (fix_id, int(time.time()), json.dumps(metrics_json),
         json.dumps(delta_json), verdict),
    )
    conn.commit()
    return cursor.lastrowid


def get_fix_measurements(conn, fix_id):
    rows = conn.execute(
        "SELECT * FROM fix_measurements WHERE fix_id = ? ORDER BY measured_at",
        (fix_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_latest_fix_measurement(conn, fix_id):
    row = conn.execute(
        "SELECT * FROM fix_measurements WHERE fix_id = ? ORDER BY measured_at DESC LIMIT 1",
        (fix_id,),
    ).fetchone()
    return dict(row) if row else None


def insert_alert(conn, level, project, message):
    conn.execute(
        "INSERT INTO alerts (created_at, level, project, message) VALUES (?, ?, ?, ?)",
        (int(time.time()), level, project, message),
    )


def query_sessions(conn, account=None, since=None):
    sql = "SELECT * FROM sessions WHERE 1=1"
    params = []
    if account and account != "all":
        sql += " AND account = ?"
        params.append(account)
    if since:
        sql += " AND timestamp >= ?"
        params.append(since)
    sql += " ORDER BY timestamp DESC"
    return conn.execute(sql, params).fetchall()


def query_alerts(conn, limit=20):
    return conn.execute(
        "SELECT * FROM alerts ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()


def clear_alerts(conn):
    conn.execute("DELETE FROM alerts")
    conn.commit()


def get_session_count(conn):
    return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def insert_claude_ai_usage(conn, row):
    conn.execute(
        """INSERT INTO claude_ai_usage
           (account_label, timestamp, tokens_used, tokens_limit,
            window_pct, window_start, window_end, status, raw_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            row["account_label"], row["timestamp"], row["tokens_used"],
            row["tokens_limit"], row["window_pct"], row["window_start"],
            row["window_end"], row["status"], row.get("raw_json", ""),
        ),
    )


def get_latest_claude_ai_usage(conn):
    return conn.execute("""
        SELECT c1.* FROM claude_ai_usage c1
        INNER JOIN (
            SELECT account_label, MAX(timestamp) as max_ts
            FROM claude_ai_usage GROUP BY account_label
        ) c2 ON c1.account_label = c2.account_label AND c1.timestamp = c2.max_ts
        ORDER BY c1.account_label
    """).fetchall()


def get_claude_ai_history(conn, account_label=None, hours=24):
    since = int(time.time()) - (hours * 3600)
    if account_label:
        return conn.execute(
            "SELECT * FROM claude_ai_usage WHERE account_label = ? AND timestamp >= ? ORDER BY timestamp",
            (account_label, since),
        ).fetchall()
    return conn.execute(
        "SELECT * FROM claude_ai_usage WHERE timestamp >= ? ORDER BY timestamp",
        (since,),
    ).fetchall()


# --- Daily snapshots ---

def upsert_daily_snapshot(conn, date_str, account, project, total_tokens, total_cost, cache_hit_rate, session_count):
    conn.execute(
        """INSERT INTO daily_snapshots (date, account, project, total_tokens, total_cost_usd, cache_hit_rate, session_count)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(date, account, project) DO UPDATE SET
             total_tokens=excluded.total_tokens,
             total_cost_usd=excluded.total_cost_usd,
             cache_hit_rate=excluded.cache_hit_rate,
             session_count=excluded.session_count""",
        (date_str, account, project, total_tokens, total_cost, cache_hit_rate, session_count),
    )


def get_daily_snapshots(conn, account=None, days=7):
    from datetime import datetime, timezone, timedelta
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    sql = "SELECT * FROM daily_snapshots WHERE date >= ?"
    params = [since]
    if account and account != "all":
        sql += " AND account = ?"
        params.append(account)
    sql += " ORDER BY date"
    return conn.execute(sql, params).fetchall()


# --- Baseline overhead readings (v4.5.0) ---

def insert_baseline_reading(timestamp, total_tokens, sources, conn=None):
    """Insert a new baseline reading. Returns the row id.

    timestamp: ISO-8601 string (from baseline_scanner.scan_baseline)
    total_tokens: int — sum of per-source token counts
    sources: list[dict] — will be json-serialised into sources_json
    conn: optional connection; opens one if not provided
    """
    own = conn is None
    if own:
        conn = get_conn()
    try:
        snapshot_date = (timestamp or "")[:10]  # YYYY-MM-DD
        cur = conn.execute(
            """INSERT INTO baseline_readings
               (timestamp, total_tokens, sources_json, snapshot_date)
               VALUES (?, ?, ?, ?)""",
            (timestamp, int(total_tokens or 0), json.dumps(sources or []), snapshot_date),
        )
        if own:
            conn.commit()
        return cur.lastrowid
    finally:
        if own:
            conn.close()


def _row_to_baseline_dict(row):
    if row is None:
        return None
    try:
        sources = json.loads(row["sources_json"]) if row["sources_json"] else []
    except (ValueError, TypeError):
        sources = []
    return {
        "id": row["id"],
        "timestamp": row["timestamp"],
        "total_tokens": row["total_tokens"],
        "snapshot_date": row["snapshot_date"],
        "sources": sources,
    }


def get_baseline_readings(days=14, conn=None):
    """Return up to `days` baseline readings (one per day, latest per day),
    newest first. Empty list if table has no rows."""
    own = conn is None
    if own:
        conn = get_conn()
    try:
        rows = conn.execute(
            """SELECT id, timestamp, total_tokens, sources_json, snapshot_date
               FROM baseline_readings br1
               WHERE id = (
                 SELECT MAX(id) FROM baseline_readings br2
                 WHERE br2.snapshot_date = br1.snapshot_date
               )
               ORDER BY snapshot_date DESC
               LIMIT ?""",
            (int(days),),
        ).fetchall()
        return [_row_to_baseline_dict(r) for r in rows]
    finally:
        if own:
            conn.close()


def get_latest_baseline(conn=None):
    """Most recent baseline reading as a dict, or None."""
    own = conn is None
    if own:
        conn = get_conn()
    try:
        row = conn.execute(
            """SELECT id, timestamp, total_tokens, sources_json, snapshot_date
               FROM baseline_readings
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        return _row_to_baseline_dict(row)
    finally:
        if own:
            conn.close()


def get_previous_baseline(conn=None):
    """Second-most-recent baseline reading (for SOS delta), or None."""
    own = conn is None
    if own:
        conn = get_conn()
    try:
        row = conn.execute(
            """SELECT id, timestamp, total_tokens, sources_json, snapshot_date
               FROM baseline_readings
               ORDER BY id DESC LIMIT 1 OFFSET 1"""
        ).fetchone()
        return _row_to_baseline_dict(row)
    finally:
        if own:
            conn.close()


def prune_old_baseline_readings(days=90, conn=None):
    """v4.5.3 M-2 — retention policy on baseline_readings.

    Deletes rows whose snapshot_date is older than `days` days back from
    today's UTC date. Returns the count of deleted rows.

    90 days is enough for the dod/wow/7-day-drift rules and the daily
    brief sparkline, and prevents unbounded growth for long-lived
    installations. Called at end of each successful scan run.

    Safe to run on an empty table (returns 0).
    """
    from datetime import date, timedelta
    own = conn is None
    if own:
        conn = get_conn()
    try:
        cutoff = (date.today() - timedelta(days=int(days))).isoformat()
        cursor = conn.execute(
            "DELETE FROM baseline_readings WHERE snapshot_date < ?",
            (cutoff,),
        )
        if own:
            conn.commit()
        return cursor.rowcount or 0
    finally:
        if own:
            conn.close()


# --- Window burns ---

def insert_window_burn(conn, account, window_start, window_end, tokens_used, tokens_limit, pct_used, hit_limit):
    conn.execute(
        """INSERT INTO window_burns (account, window_start, window_end, tokens_used, tokens_limit, pct_used, hit_limit)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (account, window_start, window_end, tokens_used, tokens_limit, pct_used, hit_limit),
    )


def get_window_burns(conn, account=None, limit=7):
    sql = "SELECT * FROM window_burns"
    params = []
    if account and account != "all":
        sql += " WHERE account = ?"
        params.append(account)
    sql += " ORDER BY window_start DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


# --- Insights ---

def insert_insight(conn, account, project, insight_type, message, detail_json="{}"):
    conn.execute(
        """INSERT INTO insights (created_at, account, project, insight_type, message, detail_json, dismissed)
           VALUES (?, ?, ?, ?, ?, ?, 0)""",
        (int(time.time()), account, project, insight_type, message, detail_json),
    )


def get_insights(conn, account=None, dismissed=0, limit=50):
    """Return insights de-duplicated on (insight_type, project, message).

    The debounce/GC asymmetry in insights.py (12h debounce vs
    24h GC) lets 1-2 rows coexist per (type, project, message)
    tuple. Collapse to the most recent row.

    Key deliberately includes message so window_risk snapshots
    (which differ by numeric text — '48%' vs '39%') survive as
    distinct cards. True text-identical duplicates collapse.
    """
    sql = "SELECT * FROM insights WHERE dismissed = ?"
    params = [dismissed]
    if account and account != "all":
        sql += " AND (account = ? OR account = 'all' OR account IS NULL OR account = '')"
        params.append(account)
    sql += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit * 2)  # over-fetch so dedup still yields `limit`

    rows = conn.execute(sql, params).fetchall()

    seen = set()
    deduped = []
    for row in rows:
        key = (row["insight_type"], row["project"], row["message"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(row)
        if len(deduped) >= limit:
            break
    return deduped


def dismiss_insight(conn, insight_id):
    conn.execute("UPDATE insights SET dismissed = 1 WHERE id = ?", (insight_id,))
    conn.commit()


def get_db_size_mb():
    """Size of the database actually in use, or 0 if there is none.

    Was os.path.getsize(DB_PATH), which reported 0 for any user whose live DB
    was the ~/.burnctl one -- DB_PATH names where a database WOULD be created,
    resolved_db_path() names the one that exists.
    """
    path = resolved_db_path()
    if path is None:
        return 0
    try:
        return round(os.path.getsize(path) / (1024 * 1024), 2)
    except OSError:
        return 0


# ── claude.ai browser tracking ──

def get_claude_ai_accounts_all(conn):
    """Get all claude_ai_accounts rows."""
    return [dict(r) for r in conn.execute("SELECT * FROM claude_ai_accounts").fetchall()]


def get_claude_ai_account(conn, account_id):
    row = conn.execute("SELECT * FROM claude_ai_accounts WHERE account_id = ?", (account_id,)).fetchone()
    return dict(row) if row else None


# v5 clean architecture: upsert_claude_ai_account() was REMOVED. It was the
# only writer of a real value into claude_ai_accounts.session_key (from the
# credential sync / setup paths, now gone). Per the ADD-only schema rule the
# session_key column is kept but left permanently empty (see
# _migrate_wipe_session_keys below). Do not reintroduce a writer for it.


def update_claude_ai_account_status(conn, account_id, status, last_error=None):
    now = int(time.time())
    conn.execute(
        "UPDATE claude_ai_accounts SET status=?, last_polled=?, last_error=?, updated_at=? WHERE account_id=?",
        (status, now, last_error, now, account_id),
    )
    conn.commit()


def clear_claude_ai_session(conn, account_id):
    # v5: session_key is wiped to NULL (not '') — the column is permanently
    # empty under the clean architecture. org_id is cleared and the account
    # returns to 'unconfigured'.
    now = int(time.time())
    conn.execute(
        "UPDATE claude_ai_accounts SET session_key=NULL, org_id='', status='unconfigured', updated_at=? WHERE account_id=?",
        (now, account_id),
    )
    conn.commit()


def insert_claude_ai_snapshot(conn, account_id, data):
    """Insert a snapshot, auto-purge old ones (keep last 200 per account)."""
    now = int(time.time())
    conn.execute(
        """INSERT OR REPLACE INTO claude_ai_snapshots
           (account_id, polled_at, window_start, window_end,
            tokens_used, tokens_limit, messages_used, messages_limit,
            pct_used, plan, raw_response,
            five_hour_utilization, seven_day_utilization,
            extra_credits_used, extra_credits_limit)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (account_id, now,
         data.get("window_start") or 0, data.get("window_end") or 0,
         data.get("tokens_used", 0), data.get("tokens_limit", 0),
         data.get("messages_used", 0), data.get("messages_limit", 0),
         max(
             data.get("pct_used", 0) or 0,
             data.get("five_hour_utilization", 0) or 0,
             data.get("seven_day_utilization", 0) or 0,
         ), data.get("plan", ""),
         data.get("raw", ""),
         data.get("five_hour_utilization", 0),
         data.get("seven_day_utilization", 0),
         data.get("extra_credits_used", 0),
         data.get("extra_credits_limit", 0)),
    )
    # Auto-purge: keep last 200 per account
    conn.execute(
        """DELETE FROM claude_ai_snapshots WHERE account_id = ? AND id NOT IN (
             SELECT id FROM claude_ai_snapshots WHERE account_id = ?
             ORDER BY polled_at DESC LIMIT 200
           )""",
        (account_id, account_id),
    )
    conn.commit()


def get_latest_claude_ai_snapshot(conn, account_id):
    row = conn.execute(
        "SELECT * FROM claude_ai_snapshots WHERE account_id = ? ORDER BY polled_at DESC LIMIT 1",
        (account_id,),
    ).fetchone()
    if not row:
        return None
    d = dict(row)
    d.pop("raw_response", None)
    return d


def get_claude_ai_snapshot_history(conn, account_id, limit=48):
    rows = conn.execute(
        "SELECT * FROM claude_ai_snapshots WHERE account_id = ? ORDER BY polled_at DESC LIMIT ?",
        (account_id, limit),
    ).fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        d.pop("raw_response", None)
        out.append(d)
    return out


# ── Settings ──

def get_setting(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    value = row["value"]
    if isinstance(value, str) and value.startswith("v1:"):
        master_key = os.environ.get("BURNCTL_MASTER_KEY")
        if not master_key:
            raise RuntimeError(
                f"BURNCTL_MASTER_KEY not set; cannot decrypt settings.{key}"
            )
        return _crypto_decrypt(value, master_key)
    return value


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def cost_text(known, unknown_rows, places=2):
    """A cost for display, when `unknown_rows` of its requests have no price.

    Same three cases as `burnctl stats`: "$1.23", "$1.23?" (a partial total)
    and "unknown". SUM() skips NULLs, so `known` alone cannot tell them apart.
    """
    if unknown_rows and not known:
        return "unknown"
    return f"${known or 0:.{places}f}" + ("?" if unknown_rows else "")


def get_real_story_insights():
    """Compute verified story cards from actual DB data. Returns a list of dicts."""
    conn = get_conn()
    stories = []
    now = int(time.time())
    cutoff_30d = now - 30 * 86400
    cutoff_14d = now - 14 * 86400
    total_analyzed = conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE timestamp > ?", (cutoff_30d,)
    ).fetchone()[0]

    # STORY 1 — Model mismatch: Opus doing Sonnet-level work
    rows = conn.execute(
        "SELECT project, account, AVG(output_tokens) as avg_out, COUNT(*) as sessions "
        "FROM sessions "
        "WHERE model LIKE '%opus%' AND timestamp > ? "
        "GROUP BY project "
        "HAVING avg_out < 300 AND sessions > 100 "
        "ORDER BY sessions DESC",
        (cutoff_30d,),
    ).fetchall()
    for r in rows:
        stories.append({
            "type": "model_mismatch", "badge": "Model Mismatch",
            "account": r["account"],
            "title": f"{r['project']}: Opus doing Sonnet-level work",
            "finding": (
                f"{r['sessions']} sessions, avg {int(r['avg_out'])} tokens output — "
                f"Opus costs 5x Sonnet for same output"
            ),
            "what_to_do": "Add to CLAUDE.md: use claude-sonnet for tasks with short expected outputs",
            "action": "Switch to claude-sonnet for short-output tasks",
            "verified": True,
            "sessions_analyzed": r["sessions"],
        })

    # STORY 2 — Floundering (repeated tool failures)
    rows = conn.execute(
        "SELECT project, account, COUNT(*) as events "
        "FROM waste_events "
        "WHERE pattern_type = 'floundering' AND detected_at > ? "
        "GROUP BY project "
        "HAVING events > 5 "
        "ORDER BY events DESC LIMIT 3",
        (cutoff_30d,),
    ).fetchall()
    for r in rows:
        stories.append({
            "type": "floundering_detected", "badge": "Got Stuck",
            "account": r["account"],
            "title": f"{r['project']}: Claude got stuck {r['events']} times",
            "finding": (
                f"Detected {r['events']} sessions where the same tool call "
                f"failed 3+ times consecutively"
            ),
            "what_to_do": "Add to CLAUDE.md: after 3 failed tool calls of same type, skip and log",
            "action": "After 3 failed tool calls, stop and skip — never retry blindly",
            "verified": True,
            "sessions_analyzed": r["events"],
        })

    # STORY 3 — Repeated reads
    rows = conn.execute(
        "SELECT project, account, COUNT(*) as events "
        "FROM waste_events "
        "WHERE pattern_type = 'repeated_reads' AND detected_at > ? "
        "GROUP BY project "
        "HAVING events > 3 "
        "ORDER BY events DESC LIMIT 3",
        (cutoff_30d,),
    ).fetchall()
    for r in rows:
        stories.append({
            "type": "repeated_reads", "badge": "Repeated Reads",
            "account": r["account"],
            "title": f"{r['project']}: Same files read {r['events']} times",
            "finding": (
                f"Detected {r['events']} sessions where the same file was "
                f"read 3+ times in a single session"
            ),
            "what_to_do": "Add to CLAUDE.md: read a file once, store key info, do not re-read",
            "action": "Read each file once at session start. Pass summaries between phases.",
            "verified": True,
            "sessions_analyzed": r["events"],
        })

    # STORY 4 — Subagent cost spike
    row = conn.execute(
        "SELECT parent_session_id, project, account, "
        "  COUNT(*) as subagent_count, "
        "  SUM(cost_usd) as subagent_cost, "
        "  SUM(cost_usd IS NULL) as unpriced "
        "FROM sessions "
        "WHERE is_subagent = 1 AND timestamp > ? "
        "GROUP BY parent_session_id "
        "HAVING subagent_count > 5 "
        "ORDER BY subagent_cost DESC LIMIT 1",
        (cutoff_30d,),
    ).fetchone()
    if row and row["subagent_count"]:
        if not row["unpriced"]:
            spend = f"costing ${row['subagent_cost']:.2f} API equivalent"
        elif row["subagent_cost"]:
            spend = (f"costing at least ${row['subagent_cost']:.2f} API "
                     f"equivalent ({row['unpriced']} of unknown cost)")
        else:
            spend = "cost unknown"
        stories.append({
            "type": "subagent_spike", "badge": "Sub-agent Spike",
            "account": row["account"],
            "title": f"{row['project']}: One session spawned {row['subagent_count']} sub-agents",
            "finding": (
                f"Single parent session created {row['subagent_count']} sub-agents "
                f"{spend} — "
                f"invisible without sub-agent tracking"
            ),
            "what_to_do": "Add max sub-agent limit to your agent orchestration",
            "verified": True,
            "sessions_analyzed": row["subagent_count"],
        })

    # STORY 5 — Daily cost spike
    # A day with any unknown cost has no true total: counting it as a low day
    # would shrink the average and invent a spike. Compare known days only.
    all_days = conn.execute(
        "SELECT date(timestamp, 'unixepoch') as day, SUM(cost_usd) as daily_cost, "
        "SUM(cost_usd IS NULL) as unpriced "
        "FROM sessions WHERE timestamp > ? "
        "GROUP BY day ORDER BY daily_cost DESC",
        (cutoff_14d,),
    ).fetchall()
    daily_rows = [r for r in all_days if not r["unpriced"]]
    left_out = len(all_days) - len(daily_rows)
    if len(daily_rows) >= 3:
        avg_daily = sum(r["daily_cost"] for r in daily_rows) / len(daily_rows)
        top = daily_rows[0]
        if avg_daily > 0 and top["daily_cost"] > 3 * avg_daily:
            multiplier = round(top["daily_cost"] / avg_daily, 1)
            stories.append({
                "type": "cost_spike_day", "badge": "Cost Spike",
                "account": None,
                "title": f"{top['day'][5:]}: {multiplier}x your normal daily spend",
                "finding": (
                    f"Highest day was ${top['daily_cost']:.2f} API equiv — "
                    f"{multiplier}x your 14-day average of ${avg_daily:.2f}"
                    + (f" ({left_out} day(s) left out: cost unknown)"
                       if left_out else "")
                ),
                "what_to_do": "Check what ran that day. Add daily budget alerts to catch this earlier.",
                "verified": True,
                "sessions_analyzed": total_analyzed,
            })

    conn.close()
    return stories

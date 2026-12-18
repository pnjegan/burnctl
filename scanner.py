import json
import os
import re
import sys
import time
import threading
from datetime import datetime, timezone

from config import UNKNOWN_PROJECT, MODEL_PRICING

# pricing.py holds the dated, sourced, version-keyed rate table. It must be in
# package.json `files` or it is absent from the npm tarball; a hard import here
# would then crash every shipped command. Degrade instead of crashing — but
# NAME the degradation in cost_source, because a tool that silently falls back
# to a stale rate table is the exact failure this module was fixing.
try:
    import pricing as pricing_table
except ImportError:  # pragma: no cover - only when the tarball is incomplete
    pricing_table = None
from db import (
    get_conn, insert_session, get_accounts_config, get_project_map_config,
    insert_lifecycle_event, insert_mcp_warning,
    insert_baseline_reading, get_baseline_readings,
    prune_old_baseline_readings,
    upsert_daily_snapshot,
)
from insights import generate_insights

_last_scan_time = 0
_scan_lock = threading.Lock()  # serializes scan_all() across threads


def get_last_scan_time():
    return _last_scan_time


def is_scan_running():
    """Non-blocking check — True if a scan is currently holding the lock."""
    acquired = _scan_lock.acquire(blocking=False)
    if acquired:
        _scan_lock.release()
        return False
    return True


BATCH_FLUSH_SIZE = 10_000


_MAX_LINE_BYTES = 1_000_000

# Populated during _scan_all_locked — reset at the start of every scan.
# Reads + writes only happen under _scan_lock: every consumer of
# _safe_line_iter (scan_jsonl_file, _infer_project_from_jsonl,
# _iter_messages, extract_subagent_prompt) is invoked inside
# _scan_all_locked. Do not mutate this set from any other code path
# without adding explicit locking.
#
# We track distinct files only, not a per-line count, because the
# same physical oversized line is seen by 3 different scan passes
# (_infer_project_from_jsonl, scan_jsonl_file, scan_lifecycle_events)
# — a per-trip counter inflates the user-visible number by Nx.
_oversized_files: set = set()


def _safe_line_iter(filepath, file_obj, start_offset=0):
    """Yield lines from an already-open file, skipping lines
    larger than _MAX_LINE_BYTES. Skipped lines add `filepath`
    to the module-level _oversized_files set so a single
    summary line can be printed at scan end instead of a
    per-line WARNING burst.

    Caller owns the open() (so it can do file_obj.tell() after
    the loop for incremental-scan offset tracking). The helper
    just loops and guards each line.
    """
    if start_offset:
        file_obj.seek(start_offset)
    for line in file_obj:
        if len(line) > _MAX_LINE_BYTES:
            _oversized_files.add(filepath)
            continue
        yield line


def normalize_model(model_str):
    if not model_str:
        return "claude-sonnet"
    m = model_str.lower()
    if "opus" in m:
        return "claude-opus"
    if "haiku" in m:
        return "claude-haiku"
    return "claude-sonnet"


def resolve_project(folder_path, project_map=None):
    if project_map is None:
        project_map = get_project_map_config()
    path_lower = folder_path.lower()
    for project_name, info in project_map.items():
        for kw in info["keywords"]:
            if kw in path_lower:
                return project_name, info["account"]
    return UNKNOWN_PROJECT, "personal_max"


def _family_from_raw(model_raw):
    """The pricing family actually NAMED in the model string, or None.

    This single distinction is the difference between an approximation and an
    invention, and getting it wrong in both directions is how this function has
    now been wrong twice.

    normalize_model() answers "claude-sonnet" for any string without "opus" or
    "haiku" in it -- including "gpt-5.6-sol", "<synthetic>" and "". That DEFAULT
    is what billed unnameable models at Sonnet rates. But the first fix threw
    out the derived families with the defaulted one, so "claude-sonnet-4-5",
    "claude-opus-4-1" and "claude-3-5-sonnet-20241022" -- real, shipping models
    that simply are not among pricing.py's 13 exact ids -- priced as unknown and
    their real money left every total. pricing.legacy_drift() says the legacy
    sonnet rate is "exactly right on input/output/cache_read", so for
    sonnet-4-5 the old number was CORRECT and None was a regression.

    So: a family token present in the string is evidence, and the family table
    is a documented approximation of it. No family token is no evidence, and
    the answer is None. Fable is deliberately absent: it has no legacy family
    rate, and pricing it as sonnet is the $10-billed-as-$3 error pricing.py
    warns about -- an exact id or nothing.
    """
    if not model_raw:
        return None
    m = str(model_raw).strip().lower()
    # "gpt-sonnet-9" and "llama-haiku-70b" are not Claude models, and charging
    # them a Claude family rate is the same invention by a longer route. A bare
    # family word is accepted because that is how these models are spoken about
    # and it still names a family unambiguously.
    if "claude" not in m and m not in ("opus", "sonnet", "haiku"):
        return None
    # Precedence deliberately matches normalize_model's, so the family used for
    # the rate can never disagree with the family stored in the `model` column.
    if "opus" in m:
        return "claude-opus"
    if "haiku" in m:
        return "claude-haiku"
    if "sonnet" in m:
        return "claude-sonnet"
    return None


def compute_cost(model, input_tokens, output_tokens, cache_read, cache_create,
                 model_raw=None, cache_5m=None, cache_1h=None):
    """Cost for one billed request, in USD.

    Returns (cost, source). `source` is 'transcript-exact' when the full model
    ID was priced from pricing.py, or None when we fell back to the legacy
    family table in config.MODEL_PRICING.

    Two reasons the published rate is preferred over the family table:

    1. The family table carries Claude 3-era rates (opus $15/$75 against a
       real $5/$25) and `normalize_model` discards the version, so Opus 4.8
       and Opus 5 were billed identically.
    2. It has a SINGLE cache_write rate and therefore cannot express a 1-hour
       cache write, which costs 2.00x input against the 5-minute 1.25x. This
       corpus uses 1-hour writes heavily, so those rows were UNDER-charged
       even where the input/output rates happened to agree.

    Three outcomes, not two:
      transcript-exact  pricing.py carries this exact model id.
      family-approx     the string names a family (opus/sonnet/haiku) but not
                        an id pricing.py carries. Legacy family table, labelled.
      unpriced          the string names no family at all -> cost is None.
    This reverses a deliberate earlier choice, so the reasoning is recorded:
    the old rule was "an unpriced model must never cost 0", which is right, but
    it offered only two options -- 0 or a guess -- and took the guess. The guess
    was always a Sonnet guess, because normalize_model() answers "claude-sonnet"
    for everything that is not opus or haiku, an empty model string included. So
    a model burnctl could not name was billed at Claude-3-era Sonnet rates and
    stored with cost_source NULL, which on 79.3% of historical rows means
    "legitimately legacy-priced" -- the invention was indistinguishable from the
    real thing. None is the third option: not 0, not a guess, and SQL NULL once
    stored. Callers must not coerce it; analyzer counts these rows instead.
    """
    if pricing_table is None:
        # The rate table did not ship. Fall back, and say so, so the row is
        # identifiable later instead of passing as a measured figure.
        rates = MODEL_PRICING.get(model, MODEL_PRICING["claude-sonnet"])
        cost = 0.0
        cost += (input_tokens / 1_000_000) * rates["input"]
        cost += (output_tokens / 1_000_000) * rates["output"]
        cost += (cache_read / 1_000_000) * rates["cache_read"]
        cost += (cache_create / 1_000_000) * rates["cache_write"]
        return round(cost, 8), "legacy-pricing-module-missing"

    if model_raw:
        tokens = {
            "input": input_tokens,
            "output": output_tokens,
            "cache_read": cache_read,
        }
        if cache_5m is None and cache_1h is None:
            tokens["cache_5m"] = cache_create
        else:
            tokens["cache_5m"] = cache_5m or 0
            tokens["cache_1h"] = cache_1h or 0
        exact = pricing_table.cost_of(model_raw, tokens)
        if exact is not None:
            return round(exact, 8), "transcript-exact"

    # Not an exact id. Three-way, not two-way:
    family = _family_from_raw(model_raw)
    if family is None:
        # No family named in the string, so nothing to approximate from.
        return None, "unpriced"
    # A real Claude model outside pricing.py's exact ids. The legacy family
    # table is an approximation of it -- labelled, so a reader can tell it from
    # a transcript-exact figure and from the historical NULL rows.
    rates = MODEL_PRICING[family]
    cost = 0.0
    cost += (input_tokens / 1_000_000) * rates["input"]
    cost += (output_tokens / 1_000_000) * rates["output"]
    cost += (cache_read / 1_000_000) * rates["cache_read"]
    cost += (cache_create / 1_000_000) * rates["cache_write"]
    return round(cost, 8), "family-approx"


def parse_timestamp(ts_str):
    if not ts_str:
        return None
    try:
        clean = ts_str.replace("Z", "").replace("+00:00", "")
        if "." in clean:
            clean = clean.split(".")[0]
        if "T" in clean:
            dt = datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S")
            return int(dt.replace(tzinfo=timezone.utc).timestamp())
    except Exception:
        pass
    return None


def _detect_compaction(session_rows):
    """Detect compaction events: a >30% drop in total inbound context
    (input_tokens + cache_read_tokens) between consecutive turns in a session.
    We use total context size because under Claude Code's prompt caching the
    bulk of the prompt lives in cache_read_tokens while input_tokens stays near
    zero — watching input_tokens alone misses every real compaction."""
    events = []
    for i in range(1, len(session_rows)):
        prev = session_rows[i - 1]
        curr = session_rows[i]
        prev_ctx = prev.get("input_tokens", 0) + prev.get("cache_read_tokens", 0)
        curr_ctx = curr.get("input_tokens", 0) + curr.get("cache_read_tokens", 0)
        if prev_ctx > 1000 and curr_ctx < prev_ctx * 0.7:
            events.append((i, prev_ctx, curr_ctx))
    return events


def _to_int(v):
    try:
        return max(int(v or 0), 0)
    except (TypeError, ValueError):
        return 0


def _parse_line(line):
    """Parse a single JSONL line into a raw row dict, or None if invalid."""
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None

    # Prefer Claude Code's per-conversation sessionId. `uuid` is per-MESSAGE
    # (unique every row) and using it as session_id silently breaks every
    # per-session metric (compaction, session_depth, sessions_today).
    session_id = obj.get("sessionId") or obj.get("session_id") or obj.get("uuid", "")
    ts_str = obj.get("timestamp") or obj.get("ts", "")
    ts = parse_timestamp(ts_str) if isinstance(ts_str, str) else (int(ts_str) if ts_str else None)
    if not ts:
        return None

    model_raw = obj.get("model", "")
    if not model_raw and "message" in obj:
        model_raw = obj["message"].get("model", "")

    # Claude Code writes one JSONL line per assistant content block, so a
    # single billed API request can appear as several lines that all repeat
    # the same usage (same requestId, timestamps 1-2s apart — which dodges
    # the UNIQUE(session_id, timestamp, model) constraint). requestId
    # (fallback: message.id) identifies the billed request; insert dedupes
    # on (session_id, request_id) so each request bills exactly once.
    request_id = obj.get("requestId") or ""
    if not request_id and isinstance(obj.get("message"), dict):
        request_id = obj["message"].get("id") or ""

    usage = {}
    if "message" in obj and isinstance(obj["message"], dict):
        usage = obj["message"].get("usage", {})
    if not usage:
        usage = obj.get("usage", {})

    input_tokens = _to_int(usage.get("input_tokens"))
    output_tokens = _to_int(usage.get("output_tokens"))
    cache_read = _to_int(usage.get("cache_read_input_tokens"))
    cache_create = _to_int(usage.get("cache_creation_input_tokens"))

    # Claude Code splits cache creation by requested TTL. A 1-hour write costs
    # 2.00x input against the 5-minute 1.25x, so collapsing the two under-bills
    # every 1-hour write. Absent on older lines, where cache_create is treated
    # as 5-minute (its historical meaning).
    cache_split = usage.get("cache_creation")
    cache_5m = cache_1h = None
    if isinstance(cache_split, dict):
        cache_5m = _to_int(cache_split.get("ephemeral_5m_input_tokens"))
        cache_1h = _to_int(cache_split.get("ephemeral_1h_input_tokens"))

    if input_tokens == 0 and output_tokens == 0:
        return None

    model = normalize_model(model_raw)
    cost, cost_source = compute_cost(
        model, input_tokens, output_tokens, cache_read, cache_create,
        model_raw=model_raw, cache_5m=cache_5m, cache_1h=cache_1h)
    model_exact = (pricing_table.normalise_model(model_raw)
                   if pricing_table is not None else None)

    return {
        "session_id": session_id,
        "timestamp": ts,
        "request_id": request_id or None,
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_creation_tokens": cache_create,
        "cost_usd": cost,
        "model_exact": model_exact,
        "cost_source": cost_source,
        "compaction_detected": 0,
        "tokens_before_compact": None,
        "tokens_after_compact": None,
    }


def _get_scan_state(conn, filepath):
    """Get (last_offset, lines_processed) for a file, or (0, 0) if new."""
    row = conn.execute(
        "SELECT last_offset, lines_processed FROM scan_state WHERE file_path = ?",
        (filepath,),
    ).fetchone()
    if row:
        return row[0] or 0, row[1] or 0
    return 0, 0


def _set_scan_state(conn, filepath, offset, lines_processed):
    now = int(time.time())
    conn.execute(
        """INSERT INTO scan_state (file_path, last_offset, last_scanned, lines_processed)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(file_path) DO UPDATE SET
             last_offset=excluded.last_offset,
             last_scanned=excluded.last_scanned,
             lines_processed=excluded.lines_processed""",
        (filepath, offset, now, lines_processed),
    )


def _prune_orphaned_scan_state(conn, dry_run: bool = False) -> int:
    """Delete scan_state rows whose file_path no longer exists on disk.

    F-02 partial: addresses orphan accumulation from directory renames /
    JSONL removal. Hot-path integration intentionally deferred.

    If dry_run, count without deleting. Returns count (deleted, or
    would-delete in dry-run). Safe to run on empty table (returns 0).

    Caller is responsible for conn.commit() — the helper performs the
    DELETE on the connection but does not commit, so it can participate
    in a larger transaction if a future caller wires it into one.
    """
    rows = conn.execute("SELECT file_path FROM scan_state").fetchall()
    orphans = [r[0] for r in rows if r[0] and not os.path.exists(r[0])]
    if not orphans:
        return 0
    if dry_run:
        return len(orphans)
    placeholders = ",".join("?" * len(orphans))
    cursor = conn.execute(
        f"DELETE FROM scan_state WHERE file_path IN ({placeholders})",
        orphans,
    )
    return cursor.rowcount


def _prune_unvisited_scan_state(conn, visited_paths, walked_roots) -> int:
    """Delete scan_state rows under walked_roots that weren't visited this run.

    F-02 hot-path integration. Source of truth is the os.walk visited set;
    rows under data_paths actually walked this scan but absent from the
    visited set are orphans and get deleted. Scoped to walked_roots so
    account_filter scans don't sweep rows belonging to unfiltered accounts
    or to data_paths that failed the os.path.isdir gate.

    Returns count of deleted rows. Caller is responsible for conn.commit()
    — same contract as _prune_orphaned_scan_state.
    """
    if not walked_roots:
        return 0
    normalized_roots = [r.rstrip(os.sep) for r in walked_roots]
    rows = conn.execute("SELECT file_path FROM scan_state").fetchall()
    orphans = []
    for (path,) in rows:
        if not path or path in visited_paths:
            continue
        if any(path == r or path.startswith(r + os.sep) for r in normalized_roots):
            orphans.append(path)
    if not orphans:
        return 0
    placeholders = ",".join("?" * len(orphans))
    cursor = conn.execute(
        f"DELETE FROM scan_state WHERE file_path IN ({placeholders})",
        orphans,
    )
    return cursor.rowcount


_UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
)


def _parse_subagent_info(filepath):
    """Extract sub-agent parent linkage from source_path.

    Returns:
      (1, parent_uuid) — file is under /subagents/ AND the folder above
                         matches a UUID shape
      (1, None)        — file is under /subagents/ but the parent folder
                         isn't a valid UUID (defensive: don't store garbage
                         as parent_session_id)
      (0, None)        — file is not under /subagents/

    Expected path shape:
      .../<parent_session_uuid>/subagents/agent-<hash>.jsonl

    Claude Code JSONL format note:
      Sub-agent JSONL files write the PARENT session's UUID into their
      own `sessionId` field. This means `session_id == parent_session_id`
      for every sub-agent row in DB — not a scanner bug; that is how
      Claude Code formats its JSONL output.

      The true sub-agent identifier is the `agent-<hash>` in the
      filename (e.g. `agent-ab9d312edddc9639a.jsonl`). session_id does
      not carry it: scanner keys session_id on the sessionId field inside
      the JSONL content, so every sub-agent row inherits the parent UUID.

      What that costs, and what it does not. Rows are NOT folded together
      per parent: `insert_session` writes one row per billed request, kept
      distinct by the partial unique index on (session_id, request_id),
      and each row keeps its own `source_path`. So per-transcript and
      per-request detail survives; what is lost is only the ability to
      group by session_id alone, because siblings share one.

      Measured read-only against this machine's DB on 2026-12-02:
      29,388 sub-agent rows carry 1,063 distinct source_path values under
      761 distinct session_id values, with up to 43 distinct transcripts
      sharing a single session_id. 123 sub-agent JSONL files were on disk
      at the time (the DB reaches back past the transcripts still there).
      Numbers are for this machine, not a general property.

      Per-agent attribution therefore needs `source_path` or the
      `agent-<hash>` filename, not session_id — see the resume-audit path,
      which derives the agent id from the filename.
    """
    if "/subagents/" not in filepath:
        return 0, None
    parent_dir = filepath.split("/subagents/")[0]
    parent_uuid = os.path.basename(parent_dir)
    if parent_uuid and _UUID_PATTERN.match(parent_uuid):
        return 1, parent_uuid
    # Sub-agent file but parent folder isn't a UUID — flag as sub-agent
    # but leave parent_session_id NULL rather than store garbage.
    return 1, None


_INFER_MAX_TOOL_CALLS = 10
# Filesystem noise — top-level dirs we never want to bubble up as a
# project label (e.g. /root, /home, /tmp, /var).
_INFER_SKIP_SEGMENTS = (
    "root", "home", "tmp", "var", "opt", "etc", "usr",
    "private", "mnt", "users",
)


def _infer_project_from_jsonl(filepath, max_calls=_INFER_MAX_TOOL_CALLS):
    """Peek at the first few assistant tool_use blocks; return a likely
    project name derived from Read()/Write()/Edit() paths.

    Heuristic: for every tool call with a path-shaped input, find the
    first non-system top-level directory component and return it.
    If nothing path-like is seen, return None so the caller falls back
    to "Other". We intentionally keep the detection narrow — we do NOT
    want to invent a label from a Bash command string.
    """
    seen = 0
    candidates = []
    try:
        with open(filepath, "r", errors="replace") as f:
            for line in _safe_line_iter(filepath, f):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") != "assistant":
                    continue
                msg = obj.get("message") or {}
                if not isinstance(msg, dict):
                    continue
                content = msg.get("content")
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    if block.get("type") != "tool_use":
                        continue
                    seen += 1
                    name = (block.get("name") or "").lower()
                    if name not in ("read", "write", "edit", "multiedit"):
                        continue
                    inp = block.get("input") or {}
                    if not isinstance(inp, dict):
                        continue
                    path = (
                        inp.get("file_path")
                        or inp.get("path")
                        or inp.get("filename")
                    )
                    if not path:
                        continue
                    # Extract first non-system path segment.
                    parts = [p for p in str(path).split("/") if p]
                    for p in parts:
                        if p.lower() in _INFER_SKIP_SEGMENTS:
                            continue
                        # Skip "projects" — too generic (/root/projects/X/...)
                        if p.lower() in ("projects", "workspace", "repos"):
                            continue
                        # Skip filenames (no slash after → probably a file)
                        # i.e. only return if there is deeper path content
                        candidates.append(p)
                        break
                    if seen >= max_calls:
                        break
                if seen >= max_calls:
                    break
    except OSError:
        return None

    if not candidates:
        return None
    # Most common top-level dir wins
    from collections import Counter
    return Counter(candidates).most_common(1)[0][0]


def scan_jsonl_file(filepath, folder_path, conn, source_path="", project_map=None):
    """Parse new lines from a JSONL file using incremental offset tracking."""
    # For subagent files, resolve project from the *parent* project folder
    # (the grandparent of `subagents/`) so the subagent inherits the parent's
    # project tag even if the `subagents` directory itself has no matching
    # keyword.
    is_subagent, parent_sid = _parse_subagent_info(filepath)
    resolve_against = folder_path
    if is_subagent:
        parent_project_folder = filepath.split("/subagents/")[0]
        parent_project_folder = os.path.dirname(parent_project_folder)
        resolve_against = parent_project_folder or folder_path
    project, account = resolve_project(resolve_against, project_map)

    # Inferred project for rows that resolved to UNKNOWN_PROJECT / Other.
    # Stored as a separate column so downstream queries can COALESCE on it
    # without rewriting historical project rows.
    inferred_project = None
    if not project or project == UNKNOWN_PROJECT:
        inferred_project = _infer_project_from_jsonl(filepath)

    try:
        file_size = os.path.getsize(filepath)
    except OSError:
        return 0

    last_offset, prev_lines = _get_scan_state(conn, filepath)

    # File was truncated/rotated — reset
    if file_size < last_offset:
        last_offset = 0
        prev_lines = 0

    # Nothing new to read
    if file_size == last_offset:
        return 0

    def _flush(rows):
        """Run compaction detection + insert in one batch. Returns rows added."""
        if not rows:
            return 0
        sessions = {}
        for i, row in enumerate(rows):
            sessions.setdefault(row["session_id"], []).append(i)
        for sid, indices in sessions.items():
            indices.sort(key=lambda idx: rows[idx]["timestamp"])
            session_data = [rows[idx] for idx in indices]
            # Skip compaction detection on sub-agent files: sub-agents run in
            # short isolated contexts and their turn-to-turn token drops are
            # NOT user-initiated /compact events. Firing compaction_detected=1
            # on them produces false positives (e.g. one sub-agent session
            # had 13 "compactions" flagged — all sub-agent noise).
            if session_data and session_data[0].get("is_subagent") == 1:
                continue
            for evt_idx, before, after in _detect_compaction(session_data):
                real_idx = indices[evt_idx]
                rows[real_idx]["compaction_detected"] = 1
                rows[real_idx]["tokens_before_compact"] = before
                rows[real_idx]["tokens_after_compact"] = after
        added_local = 0
        for row in rows:
            before = conn.total_changes
            insert_session(conn, row)
            if conn.total_changes > before:
                added_local += 1
        conn.commit()
        return added_local

    raw_rows = []
    new_lines = 0
    added = 0
    try:
        with open(filepath, "r", errors="replace") as f:
            for line in _safe_line_iter(filepath, f, start_offset=last_offset):
                if not line.strip():
                    continue
                new_lines += 1
                parsed = _parse_line(line)
                if parsed:
                    parsed["project"] = project
                    parsed["account"] = account
                    parsed["source_path"] = filepath
                    parsed["is_subagent"] = is_subagent
                    parsed["parent_session_id"] = parent_sid
                    parsed["inferred_project"] = inferred_project
                    raw_rows.append(parsed)
                    # Flush batch to DB to keep memory bounded on cold scans
                    if len(raw_rows) >= BATCH_FLUSH_SIZE:
                        added += _flush(raw_rows)
                        raw_rows = []
            end_offset = f.tell()
    except Exception as e:
        print(f"[scanner] Error reading {filepath}: {e}", file=sys.stderr)
        return 0

    added += _flush(raw_rows)
    _set_scan_state(conn, filepath, end_offset, prev_lines + new_lines)
    return added


_CONTEXT_LIMIT = 1_000_000  # Max plan context cap, used for context_pct calcs
_SUBAGENT_TOOL_NAMES = ("Agent", "Task")  # Claude Code subagent-spawn tool names


def _iter_messages(filepath):
    """Yield parsed JSONL objects from a file in file order. Ignores bad JSON."""
    try:
        with open(filepath, "r", errors="replace") as f:
            for line in _safe_line_iter(filepath, f):
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def _message_usage(obj):
    """Extract the usage dict from a parsed JSONL object."""
    if "message" in obj and isinstance(obj["message"], dict):
        u = obj["message"].get("usage")
        if isinstance(u, dict):
            return u
    u = obj.get("usage")
    return u if isinstance(u, dict) else {}


def _iter_assistant_tool_uses(obj):
    """Yield tool_use blocks inside an assistant message."""
    if obj.get("type") != "assistant":
        return
    msg = obj.get("message") or {}
    if not isinstance(msg, dict):
        return
    content = msg.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            yield block


def detect_lifecycle_events(messages, session_id, project, conn):
    """Scan a parsed message list for one session; emit compact + subagent_spawn
    lifecycle events. Dedup is handled by the UNIQUE (session_id, event_type,
    timestamp) constraint. Returns count of newly-inserted events.
    """
    if not session_id or not project or not messages:
        return 0

    # Build a per-turn view: timestamp + context size (input + cache_read) +
    # tool_use blocks. Only assistant messages with usage participate in the
    # compact heuristic (matches _parse_line's filter — tool_result/user/system
    # messages have no usage and would otherwise read as ctx=0 and trigger
    # false "compacts" on every turn).
    turns = []
    for idx, obj in enumerate(messages):
        ts_raw = obj.get("timestamp") or obj.get("ts")
        ts = None
        if isinstance(ts_raw, str):
            ts = parse_timestamp(ts_raw)
        elif isinstance(ts_raw, (int, float)):
            ts = int(ts_raw)
        if not ts:
            continue
        if obj.get("type") != "assistant":
            continue
        usage = _message_usage(obj)
        input_t = usage.get("input_tokens", 0) or 0
        output_t = usage.get("output_tokens", 0) or 0
        cache_r = usage.get("cache_read_input_tokens", 0) or 0
        if input_t == 0 and output_t == 0:
            continue
        ctx = input_t + cache_r
        tool_uses = list(_iter_assistant_tool_uses(obj))
        turns.append({"turn_idx": idx, "timestamp": ts, "ctx": ctx, "tool_uses": tool_uses})

    emitted = 0

    # COMPACT: same heuristic as _detect_compaction — ctx drops >30% between
    # consecutive turns, previous ctx must be >1000 to avoid early-session noise.
    for i in range(1, len(turns)):
        prev_ctx = turns[i - 1]["ctx"]
        curr_ctx = turns[i]["ctx"]
        if prev_ctx > 1000 and curr_ctx < prev_ctx * 0.7:
            context_pct = round(prev_ctx / _CONTEXT_LIMIT * 100, 2)
            meta = json.dumps({
                "tokens_before": prev_ctx,
                "tokens_after": curr_ctx,
                "turn": turns[i]["turn_idx"],
            })
            if insert_lifecycle_event(
                conn, session_id, project, "compact",
                turns[i]["timestamp"], context_pct, meta,
            ):
                emitted += 1

    # SUBAGENT_SPAWN: every Task/Agent tool_use in an assistant message.
    for turn in turns:
        for tu in turn["tool_uses"]:
            name = tu.get("name") or ""
            if name not in _SUBAGENT_TOOL_NAMES:
                continue
            inp = tu.get("input") if isinstance(tu.get("input"), dict) else {}
            desc = str(inp.get("description") or inp.get("prompt") or "")[:200]
            context_pct = round(turn["ctx"] / _CONTEXT_LIMIT * 100, 2) if turn["ctx"] > 0 else None
            meta = json.dumps({
                "turn": turn["turn_idx"],
                "task_description": desc,
                "tool": name,
            })
            if insert_lifecycle_event(
                conn, session_id, project, "subagent_spawn",
                turn["timestamp"], context_pct, meta,
            ):
                emitted += 1

    return emitted


_WRITE_TOOL_NAMES = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
_READ_TOOL_NAMES = {"Read", "cat", "LS"}

# v3.2 — sub-agent prompt quality scoring
_COST_AMPLIFIERS = {
    "very thorough", "exhaustive", "thorough", "entire codebase",
    "all files", "every finding", "comprehensive", "complete audit",
    "everything", "all instances", "do not miss",
}
_CONSTRAINTS = {
    "only these files", "stop after", "limit to", "focus on",
    "maximum", "top 10", "top 5", "at most", "no more than",
    "within scope", "only check", "skip", "exclude", "ignore",
}


def extract_subagent_prompt(source_path):
    """Read the first user-message text from a sub-agent JSONL file.

    Returns the prompt string, or None if:
      - path is missing / unreadable
      - no user message exists in the file
      - the user message has no text content

    Never raises — any error becomes None.
    """
    if not source_path or not os.path.exists(source_path):
        return None
    try:
        with open(source_path, "r", errors="replace") as f:
            for line in _safe_line_iter(source_path, f):
                try:
                    obj = json.loads(line.strip())
                except (ValueError, json.JSONDecodeError):
                    continue
                if obj.get("type") != "user":
                    continue
                content = obj.get("message", {}).get("content", "")
                if isinstance(content, str) and content.strip():
                    return content
                if isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict) and block.get("type") == "text":
                            text = block.get("text", "")
                            if text.strip():
                                return text
    except Exception:
        return None
    return None


def score_prompt_quality(prompt_text):
    """Score a sub-agent task prompt for cost risk.

    Returns dict with verdict + evidence:
      score: 'scoped' | 'balanced' | 'unbounded' | 'unknown'
      amplifiers_found: list[str]    (exact phrases matched)
      constraints_found: list[str]
      amplifier_count, constraint_count: int
      raw_text_sample: first 200 chars

    'unknown' = prompt empty/missing — never returns a confident score
    without evidence.
    """
    if not prompt_text or len(prompt_text.strip()) < 10:
        return {
            "score": "unknown",
            "amplifiers_found": [],
            "constraints_found": [],
            "amplifier_count": 0,
            "constraint_count": 0,
            "raw_text_sample": "",
        }

    text_lower = prompt_text.lower()
    amps = sorted(a for a in _COST_AMPLIFIERS if a in text_lower)
    cons = sorted(c for c in _CONSTRAINTS if c in text_lower)

    if len(amps) == 0:
        score = "scoped"
    elif len(cons) >= len(amps):
        score = "balanced"
    else:
        score = "unbounded"

    return {
        "score": score,
        "amplifiers_found": amps,
        "constraints_found": cons,
        "amplifier_count": len(amps),
        "constraint_count": len(cons),
        "raw_text_sample": prompt_text[:200],
    }


def compute_prompt_quality_for_session(source_path, is_subagent):
    """Return 'scoped'|'balanced'|'unbounded'|'unknown' or None for
    non-sub-agent sessions. Used by both the scanner and the backfill."""
    if not is_subagent:
        return None
    prompt = extract_subagent_prompt(source_path)
    if not prompt:
        return "unknown"
    return score_prompt_quality(prompt)["score"]


def classify_session_tools(messages):
    """Walk one session's messages, return session-aggregate tool counts.

    Returns a dict with keys:
      tool_call_count, bash_count, read_count, write_count,
      grep_count, mcp_count, max_output_tokens
    """
    counts = {"tool_call_count": 0, "bash_count": 0, "read_count": 0,
              "write_count": 0, "grep_count": 0, "mcp_count": 0,
              "max_output_tokens": 0}
    for obj in messages:
        for tu in _iter_assistant_tool_uses(obj):
            name = tu.get("name") or ""
            counts["tool_call_count"] += 1
            if name == "Bash":
                counts["bash_count"] += 1
            elif name in _READ_TOOL_NAMES:
                counts["read_count"] += 1
            elif name in _WRITE_TOOL_NAMES:
                counts["write_count"] += 1
            elif name == "Grep":
                counts["grep_count"] += 1
            elif name.startswith("mcp__"):
                counts["mcp_count"] += 1
        if obj.get("type") == "assistant":
            out_tok = (_message_usage(obj) or {}).get("output_tokens", 0) or 0
            if out_tok > counts["max_output_tokens"]:
                counts["max_output_tokens"] = out_tok
    return counts


def update_session_tool_classification(conn, session_id, counts, source_path):
    """Write one TRANSCRIPT's tool counts to that transcript's rows.

    Same value repeated on each turn of that transcript — analyzer.
    subagent_intelligence() uses MAX() to collapse back to one value.

    Qualified by (session_id, source_path), and source_path is not optional.
    session_id alone does NOT identify an agent: sub-agent JSONL files write the
    PARENT session's UUID into their own sessionId field (see _parse_subagent_info
    — that is Claude Code's format, not a scanner bug), so a parent and every
    sub-agent beneath it share one session_id and are distinguished only by which
    file they came from. The caller computes these counts from ONE file, so
    `WHERE session_id=?` alone wrote each file's counts over all of its siblings'
    and whichever file the loop reached last won.

    Measured in the stored data before this change: of 16 session_ids spanning
    more than one transcript, all 16 had collapsed to a single tool_call_count
    and none kept per-transcript values; 7,184 of 12,847 rows sat in them.

    source_path is the right qualifier rather than request_id because 35,636
    historical rows (33.2%) have no request_id at all, and that count is frozen —
    identical in the Nov-16 and Dec-3 databases — so the repair has to work
    without it. scan_jsonl_file stores source_path = the transcript path, which
    is exactly what the caller is iterating.
    """
    cur = conn.execute(
        "UPDATE sessions SET "
        "  tool_call_count=?, bash_count=?, read_count=?, write_count=?, "
        "  grep_count=?, mcp_count=?, max_output_tokens=? "
        "WHERE session_id=? AND source_path=?",
        (counts["tool_call_count"], counts["bash_count"], counts["read_count"],
         counts["write_count"], counts["grep_count"], counts["mcp_count"],
         counts["max_output_tokens"], session_id, source_path),
    )
    if cur.rowcount == 0:
        # Say so rather than vanish. Keying on session_id alone always matched
        # SOMETHING; the composite needs the path string to agree with what
        # scan_jsonl_file stored. If data_paths is ever re-pointed at a symlink
        # or a ~-expanded spelling, scan_state repopulates under the new form
        # while historical rows keep the old one, and this write would silently
        # land nowhere. Writing a wrong value used to be the failure mode;
        # writing none must not be a quiet one.
        print(f"[scanner] no rows matched for tool classification: "
              f"{session_id[:12]} @ {source_path}", file=sys.stderr)


def scan_lifecycle_events(conn):
    """Iterate every file in scan_state, group messages by sessionId, run
    detect_lifecycle_events. Cheap re-reads are fine — UNIQUE constraint dedups.
    Returns (events_inserted, files_processed)."""
    rows = conn.execute("SELECT file_path FROM scan_state").fetchall()
    total_events = 0
    files_done = 0
    for r in rows:
        filepath = r[0]
        if not os.path.isfile(filepath):
            continue
        messages_by_sid = {}
        for obj in _iter_messages(filepath):
            sid = obj.get("sessionId") or obj.get("session_id") or obj.get("uuid")
            if not sid:
                continue
            messages_by_sid.setdefault(sid, []).append(obj)
        if not messages_by_sid:
            continue
        for sid, msgs in messages_by_sid.items():
            row = conn.execute(
                "SELECT project FROM sessions WHERE session_id = ? LIMIT 1", (sid,),
            ).fetchone()
            if not row or not row["project"]:
                continue
            total_events += detect_lifecycle_events(msgs, sid, row["project"], conn)
            # v3.1 — also collect tool classification for this session
            try:
                counts = classify_session_tools(msgs)
                update_session_tool_classification(conn, sid, counts, filepath)
            except Exception as e:
                print(f"[scanner] tool classification error for {sid[:12]}: {e}",
                      file=sys.stderr)
            # v3.2 — sub-agent prompt quality (only for sub-agent sessions)
            try:
                # Ask about THIS transcript, not about an arbitrary sibling.
                # `WHERE session_id=? LIMIT 1` answered "is this a sub-agent?"
                # from whichever row came first among the parent and its
                # children: with the parent first the answer was "no" and the
                # real sub-agent was skipped entirely, and when a child came
                # first its verdict was then written across the parent too.
                is_sa_row = conn.execute(
                    "SELECT is_subagent, source_path FROM sessions "
                    "WHERE session_id=? AND source_path=? LIMIT 1",
                    (sid, filepath)
                ).fetchone()
                if is_sa_row and is_sa_row["is_subagent"]:
                    pq = compute_prompt_quality_for_session(
                        is_sa_row["source_path"], True
                    )
                    if pq is not None:
                        conn.execute(
                            "UPDATE sessions SET prompt_quality=? "
                            "WHERE session_id=? AND source_path=?",
                            (pq, sid, filepath)
                        )
            except Exception as e:
                print(f"[scanner] prompt quality error for {sid[:12]}: {e}",
                      file=sys.stderr)
        files_done += 1
    conn.commit()
    return total_events, files_done


def _capture_daily_baseline(conn):
    """Capture one baseline overhead reading per UTC day.

    Idempotent: if today already has a reading, skip. Never raises — any
    exception inside scan_baseline() or the DB write is swallowed with a
    stderr warning so the caller's main scan loop never breaks.
    """
    try:
        from baseline_scanner import scan_baseline
    except Exception as e:
        print(f"[scanner] baseline scanner unavailable: {e}", file=sys.stderr)
        return
    try:
        today = datetime.now(timezone.utc).date().isoformat()
        existing = get_baseline_readings(days=1, conn=conn)
        if existing and existing[0].get("snapshot_date") == today:
            return  # already captured today
        snap = scan_baseline()
    except Exception as e:
        print(f"[scanner] baseline scan failed: {e}", file=sys.stderr)
        return
    insert_baseline_reading(
        timestamp=snap["timestamp"],
        total_tokens=snap["total_tokens"],
        sources=snap["sources"],
        conn=conn,
    )
    conn.commit()
    print(
        f"[scanner] baseline captured: {snap['total_tokens']} tokens "
        f"across {len(snap['sources'])} sources",
        file=sys.stderr,
    )


def _populate_daily_snapshots(conn):
    """Aggregate today's sessions into daily_snapshots (per account,per project).

    Idempotent via ON CONFLICT in upsert_daily_snapshot. Writes only today's
    UTC day — historical backfill is out of scope for v4.5.0.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    # Sum per (account, project) for UTC-today. timestamp is epoch seconds.
    rows = conn.execute(
        """
        SELECT
            COALESCE(account, 'unknown')   AS account,
            COALESCE(project, 'unknown')   AS project,
            SUM(COALESCE(input_tokens,0)
              + COALESCE(output_tokens,0)
              + COALESCE(cache_read_tokens,0)
              + COALESCE(cache_creation_tokens,0)) AS total_tokens,
            SUM(COALESCE(cost_usd,0))      AS total_cost,
            SUM(COALESCE(cache_read_tokens,0))  AS cache_read,
            SUM(COALESCE(input_tokens,0)
              + COALESCE(cache_creation_tokens,0)) AS input_ish,
            COUNT(DISTINCT session_id)     AS sessions
        FROM sessions
        WHERE date(timestamp, 'unixepoch') = ?
        GROUP BY account, project
        """,
        (today,),
    ).fetchall()
    for r in rows:
        total = r["total_tokens"] or 0
        cache_read = r["cache_read"] or 0
        input_ish = r["input_ish"] or 0
        denom = cache_read + input_ish
        hit_rate = (cache_read / denom) if denom else 0.0
        upsert_daily_snapshot(
            conn,
            today,
            r["account"],
            r["project"],
            int(total),
            float(r["total_cost"] or 0.0),
            float(hit_rate),
            int(r["sessions"] or 0),
        )


def scan_all(account_filter=None):
    """Walk all configured data_paths and scan JSONL files incrementally.
    Serialized via _scan_lock — concurrent callers wait for the in-flight scan."""
    global _last_scan_time
    with _scan_lock:
        return _scan_all_locked(account_filter)


def _scan_all_locked(account_filter=None):
    global _last_scan_time
    # Reset oversized-file tracking so the summary at scan end
    # reflects only this scan (no carryover from previous calls).
    _oversized_files.clear()
    conn = get_conn()
    accounts = get_accounts_config(conn)
    project_map = get_project_map_config(conn)
    total_added = 0
    files_walked = 0
    visited_paths: set = set()
    walked_roots: list = []

    for account_key, acct in accounts.items():
        if account_filter and account_key != account_filter:
            continue
        for data_path in acct.get("data_paths", []):
            if not os.path.isdir(data_path):
                print(f"[scanner] {data_path} does not exist, skipping", file=sys.stderr)
                continue
            walked_roots.append(data_path)

            for root, dirs, files in os.walk(data_path):
                for fname in files:
                    if not fname.endswith(".jsonl"):
                        continue
                    files_walked += 1
                    filepath = os.path.join(root, fname)
                    visited_paths.add(filepath)
                    added = scan_jsonl_file(filepath, root, conn, source_path=data_path, project_map=project_map)
                    total_added += added

    conn.commit()

    # Lifecycle event detection pass — reads tool_use blocks and compact events
    # from every tracked JSONL. Runs after the main scan so sessions rows exist
    # for project lookup. UNIQUE constraint makes it idempotent.
    try:
        evts, _files = scan_lifecycle_events(conn)
        if evts:
            print(f"[scanner] Lifecycle: {evts} new events", file=sys.stderr)
    except Exception as e:
        print(f"[scanner] Lifecycle detection error: {e}", file=sys.stderr)

    # v4.5.0: capture baseline overhead snapshot once per UTC day.
    # Wrapped broadly — baseline failure must never break the main scan.
    try:
        _capture_daily_baseline(conn)
    except Exception as e:
        print(f"[scanner] baseline capture failed: {e}", file=sys.stderr)

    # v4.5.3 M-2: retention — keep baseline_readings bounded at 90 days.
    try:
        deleted = prune_old_baseline_readings(days=90, conn=conn)
        if deleted > 0:
            print(
                f"[scanner] Pruned {deleted} baseline readings older than 90 days",
                file=sys.stderr,
            )
    except Exception as e:
        print(f"[scanner] baseline prune failed: {e}", file=sys.stderr)

    # F-02 hot-path: prune scan_state rows under walked data_paths that
    # weren't visited this run. Dominant orphan source in production is
    # per-file sub-agent JSONL deletion (not directory rename). Scoped to
    # walked_roots so account_filter scans don't sweep unfiltered accounts.
    try:
        pruned = _prune_unvisited_scan_state(conn, visited_paths, walked_roots)
        if pruned > 0:
            print(
                f"[scanner] Pruned {pruned} orphaned scan_state rows",
                file=sys.stderr,
            )
    except Exception as e:
        print(f"[scanner] scan_state prune failed: {e}", file=sys.stderr)

    # v4.5.0: populate daily_snapshots for today (per account,per project).
    # Idempotent via UNIQUE(date,account,project) + ON CONFLICT upsert.
    try:
        _populate_daily_snapshots(conn)
        conn.commit()
    except Exception as e:
        print(f"[scanner] daily_snapshots population failed: {e}", file=sys.stderr)

    conn.close()
    _last_scan_time = int(time.time())
    print(f"[scanner] Scanned {files_walked} files, {total_added} new rows added", file=sys.stderr)
    if _oversized_files:
        print(
            f"[scanner] Skipped oversized content in {len(_oversized_files)} "
            f"Claude Code file(s): single lines over {_MAX_LINE_BYTES:,} "
            f"bytes; the rest of each file was scanned",
            file=sys.stderr,
        )
    return total_added


def preview_paths(data_paths):
    result = []
    for p in data_paths:
        expanded = os.path.expanduser(p)
        exists = os.path.isdir(expanded)
        count = 0
        if exists:
            for root, dirs, files in os.walk(expanded):
                for fname in files:
                    if fname.endswith(".jsonl"):
                        count += 1
        result.append({"path": p, "expanded": expanded, "exists": exists, "jsonl_files": count})
    return result


def discover_claude_paths():
    import glob
    import platform
    home = os.path.expanduser("~")
    system = platform.system()

    # Platform-specific candidate directories
    if system == "Windows":
        candidates = [
            os.path.join(home, "AppData", "Roaming", "Claude", "projects"),
            os.path.join(home, "AppData", "Local", "Claude", "projects"),
            os.path.join(home, "AppData", "Roaming", "anthropic", "claude", "projects"),
            os.path.join(home, ".claude", "projects"),
        ]
    elif system == "Darwin":
        candidates = [
            os.path.join(home, ".claude", "projects"),
            os.path.join(home, "Library", "Application Support", "Claude", "projects"),
        ]
    else:  # Linux (incl. WSL2)
        candidates = [
            os.path.join(home, ".claude", "projects"),
            os.path.join(home, ".config", "claude", "projects"),
            os.path.join(home, ".local", "share", "claude", "projects"),
        ]
        # WSL2: also surface Windows-side Claude data under /mnt/c/Users/.
        # Detect WSL via /proc/version (contains 'microsoft' or 'WSL'),
        # then scan every /mnt/c/Users/*/AppData/Roaming/Claude/projects.
        is_wsl = False
        try:
            with open("/proc/version", "r") as f:
                ver = f.read().lower()
                is_wsl = ("microsoft" in ver) or ("wsl" in ver)
        except Exception:
            pass
        if is_wsl and os.path.isdir("/mnt/c/Users"):
            try:
                for uname in os.listdir("/mnt/c/Users"):
                    if uname in ("Public", "Default", "Default User", "All Users"):
                        continue
                    candidates.append(
                        f"/mnt/c/Users/{uname}/AppData/Roaming/Claude/projects"
                    )
                    candidates.append(
                        f"/mnt/c/Users/{uname}/AppData/Local/Claude/projects"
                    )
            except OSError:
                pass

    found = set()
    for c in candidates:
        if os.path.isdir(c):
            found.add(c + "/")

    # Also glob for .claude-* variants
    patterns = [
        os.path.join(home, ".claude", "projects"),
        os.path.join(home, ".claude-*", "projects"),
    ]
    for pattern in patterns:
        for match in glob.glob(pattern):
            if os.path.isdir(match):
                found.add(match + "/")

    try:
        for entry in os.listdir(home):
            if "claude" in entry.lower() and entry.startswith("."):
                candidate = os.path.join(home, entry, "projects")
                if os.path.isdir(candidate):
                    found.add(candidate + "/")
    except OSError:
        pass

    default_path = os.path.join(home, ".claude", "projects") + "/"

    result = []
    kept = set()
    for p in sorted(found):
        count = 0
        for root, dirs, files in os.walk(p):
            for fname in files:
                if fname.endswith(".jsonl"):
                    count += 1
        # Only keep paths that actually contain JSONL files, unless it's the
        # standard default (which new users will have empty until they run
        # Claude Code for the first time).
        if count > 0 or p == default_path:
            result.append({"path": p, "exists": True, "estimated_records": count})
            kept.add(p)

    # Always surface the default path as a suggestion, even if it's missing
    # on disk — new installs should see it so the user can accept it.
    if default_path not in kept:
        result.insert(0, {
            "path": default_path,
            "exists": os.path.isdir(default_path),
            "estimated_records": 0,
        })

    return sorted(result, key=lambda r: r["path"])


# ─── v2-F5: MCP warning queue generator ─────────────────────────
#
# After each scan + waste-detection pass, push actionable warnings into
# mcp_warnings. Dedup per (project, warning_type) on a 6-hour window so
# Claude Code sessions that call burnctl_get_warnings don't see the
# same alert over and over.

_MCP_WARNING_DEDUP_HOURS = 6
_LATE_COMPACT_PCT_THRESHOLD = 80
_LATE_COMPACT_MIN_COUNT = 3
_REPEATED_READS_SPIKE_PCT = 20
_BUDGET_WARNING_PCT = 0.80


def _warning_exists_recent(conn, project, warning_type, hours=_MCP_WARNING_DEDUP_HOURS):
    since = int(time.time()) - hours * 3600
    row = conn.execute(
        "SELECT 1 FROM mcp_warnings "
        "WHERE project = ? AND warning_type = ? AND created_at >= ? LIMIT 1",
        (project, warning_type, since),
    ).fetchone()
    return row is not None


def generate_mcp_warnings(conn):
    """Emit MCP warnings based on recent lifecycle/waste/budget state.
    Idempotent per project+warning_type within a 6-hour window."""
    now = int(time.time())
    seven_days = now - 7 * 86400
    fourteen_days = now - 14 * 86400
    one_day = now - 86400
    emitted = 0

    # Rule 1 — LATE_COMPACT: >=3 compacts with context_pct > 80 in last 7 days
    try:
        rows = conn.execute(
            "SELECT project, COUNT(*) AS n, AVG(context_pct_at_event) AS avg_pct "
            "FROM lifecycle_events "
            "WHERE event_type = 'compact' AND context_pct_at_event > ? "
            "  AND timestamp >= ? "
            "GROUP BY project "
            "HAVING n >= ?",
            (_LATE_COMPACT_PCT_THRESHOLD, seven_days, _LATE_COMPACT_MIN_COUNT),
        ).fetchall()
        for r in rows:
            proj = r["project"] if hasattr(r, "keys") else r[0]
            if not proj or _warning_exists_recent(conn, proj, "late_compact"):
                continue
            avg_pct = r["avg_pct"] if hasattr(r, "keys") else r[2]
            msg = (
                f"{proj} compacting late (avg {avg_pct:.0f}% context) — "
                "run /compact earlier or lower autoCompactThreshold"
            )
            insert_mcp_warning(conn, proj, None, "late_compact", msg, "amber")
            emitted += 1
    except Exception as e:
        print(f"[scanner] mcp_warnings late_compact error: {e}", file=sys.stderr)

    # Rule 2 — REPEATED_READS_SPIKE: this-week count >20% above prior-week
    try:
        curr_rows = conn.execute(
            "SELECT project, COUNT(*) AS n FROM waste_events "
            "WHERE pattern_type = 'repeated_reads' "
            "  AND detected_at >= ? GROUP BY project",
            (seven_days,),
        ).fetchall()
        prev_rows = conn.execute(
            "SELECT project, COUNT(*) AS n FROM waste_events "
            "WHERE pattern_type = 'repeated_reads' "
            "  AND detected_at >= ? AND detected_at < ? GROUP BY project",
            (fourteen_days, seven_days),
        ).fetchall()
        prev_by_proj = {
            (r["project"] if hasattr(r, "keys") else r[0]): (r["n"] if hasattr(r, "keys") else r[1])
            for r in prev_rows
        }
        for r in curr_rows:
            proj = r["project"] if hasattr(r, "keys") else r[0]
            curr_n = r["n"] if hasattr(r, "keys") else r[1]
            prev_n = prev_by_proj.get(proj, 0)
            if prev_n <= 0 or not proj:
                continue  # no prior baseline — skip spike logic
            pct = (curr_n - prev_n) / prev_n * 100
            if pct <= _REPEATED_READS_SPIKE_PCT:
                continue
            if _warning_exists_recent(conn, proj, "repeated_reads_spike"):
                continue
            top = conn.execute(
                "SELECT id FROM waste_events "
                "WHERE pattern_type = 'repeated_reads' AND project = ? "
                "  AND detected_at >= ? "
                "ORDER BY token_cost DESC LIMIT 1",
                (proj, seven_days),
            ).fetchone()
            top_id = top[0] if top else None
            tail = (f" — consider running: burnctl fix generate {top_id}"
                    if top_id is not None else "")
            msg = f"{proj} repeated_reads up {pct:.0f}% this week{tail}"
            insert_mcp_warning(conn, proj, None, "repeated_reads_spike", msg, "amber")
            emitted += 1
    except Exception as e:
        print(f"[scanner] mcp_warnings repeated_reads_spike error: {e}", file=sys.stderr)

    # Rule 3 — BUDGET_80PCT: any account over 80% of daily budget
    try:
        from analyzer import daily_budget_metrics as _dbm
        dbm = _dbm(conn, "all")
        for acct_id, b in (dbm or {}).items():
            if not b.get("has_budget"):
                continue
            limit = b.get("budget_usd") or 0
            cost = b.get("today_cost") or 0
            if limit <= 0:
                continue
            ratio = cost / limit
            if ratio < _BUDGET_WARNING_PCT:
                continue
            # Use account_id as the "project" slot so get_pending_warnings
            # retrieval works symmetrically when filtered by project.
            key = acct_id
            if _warning_exists_recent(conn, key, "budget_80pct"):
                continue
            pct = ratio * 100
            msg = f"{acct_id} at {pct:.0f}% of daily budget — slow down"
            insert_mcp_warning(conn, key, None, "budget_80pct", msg, "red")
            emitted += 1
    except Exception as e:
        print(f"[scanner] mcp_warnings budget_80pct error: {e}", file=sys.stderr)

    # Rule 4 — FLOUNDERING_LIVE: any floundering waste_event in last 24h
    try:
        rows = conn.execute(
            "SELECT DISTINCT project FROM waste_events "
            "WHERE pattern_type = 'floundering' AND detected_at >= ?",
            (one_day,),
        ).fetchall()
        for r in rows:
            proj = r["project"] if hasattr(r, "keys") else r[0]
            if not proj or _warning_exists_recent(conn, proj, "floundering_live"):
                continue
            msg = (
                f"{proj} floundering detected today — "
                "Claude is retrying the same tool. Check session."
            )
            insert_mcp_warning(conn, proj, None, "floundering_live", msg, "red")
            emitted += 1
    except Exception as e:
        print(f"[scanner] mcp_warnings floundering_live error: {e}", file=sys.stderr)

    if emitted:
        print(f"[scanner] MCP warnings: {emitted} new", file=sys.stderr)
    return emitted


def _auto_measure_fixes(conn):
    """v2-P2: Called from the periodic scan after waste detection. For every
    fix in status 'applied' or 'measuring' that has aged ≥1 day, has ≥3 new
    sessions since baseline, and hasn't been measured in the last 6 hours,
    run measure_fix() and record a fix_regressing insight if the verdict is
    worsened.

    6-hour measurement dedup prevents fix_measurements from accumulating
    288 rows/day per fix when the scanner fires every 5 minutes.
    """
    import json as _json
    try:
        from fix_tracker import measure_fix
    except ImportError:
        return 0

    rows = conn.execute(
        "SELECT id, project, created_at, baseline_json FROM fixes "
        "WHERE status IN ('applied', 'measuring') AND created_at IS NOT NULL"
    ).fetchall()

    measured = 0
    now = time.time()
    for fix in rows:
        fix_id = fix["id"]
        days_elapsed = (now - (fix["created_at"] or 0)) / 86400
        if days_elapsed < 1:
            continue
        try:
            baseline = _json.loads(fix["baseline_json"] or "{}")
        except _json.JSONDecodeError:
            continue
        baseline_at = baseline.get("captured_at", fix["created_at"] or 0)
        new_sessions = conn.execute(
            "SELECT COUNT(DISTINCT session_id) FROM sessions "
            "WHERE project = ? AND timestamp > ?",
            (fix["project"], baseline_at),
        ).fetchone()[0] or 0
        if new_sessions < 3:
            continue
        # 6-hour dedup window — skip if we measured this fix recently.
        last = conn.execute(
            "SELECT measured_at FROM fix_measurements "
            "WHERE fix_id = ? ORDER BY measured_at DESC LIMIT 1",
            (fix_id,),
        ).fetchone()
        if last and (now - last["measured_at"]) < 6 * 3600:
            continue
        delta, verdict, _metrics = measure_fix(conn, fix_id)
        measured += 1
        if verdict == "worsened":
            # Emit a fix_regressing insight so the dashboard surfaces it.
            # Use INSERT OR IGNORE-style dedup by checking for an existing
            # active insight for this fix_id in the last 24 hours.
            existing = conn.execute(
                "SELECT id FROM insights WHERE insight_type = 'fix_regressing' "
                "AND dismissed = 0 AND created_at > ? AND detail_json LIKE ?",
                (int(now) - 86400, f'%"fix_id": {fix_id}%'),
            ).fetchone()
            if not existing:
                conn.execute(
                    "INSERT INTO insights "
                    "(created_at, account, project, insight_type, message, detail_json, dismissed) "
                    "VALUES (?, 'personal_max', ?, 'fix_regressing', ?, ?, 0)",
                    (
                        int(now),
                        fix["project"],
                        f"Fix #{fix_id} regressed — waste increased after applying this fix",
                        _json.dumps({"fix_id": fix_id, "delta": delta}),
                    ),
                )
                conn.commit()
    if measured:
        print(f"[scanner] Auto-measured {measured} fix(es)", file=sys.stderr)
    return measured


def start_periodic_scan(interval_seconds=300):
    def _run():
        while True:
            try:
                scan_all()
                generate_insights()
                # v2-F5: refresh waste detection, then emit MCP warnings so
                # burnctl_get_warnings sees current state on each 5-min cycle.
                try:
                    from waste_patterns import detect_all as _detect_all
                    conn = get_conn()
                    try:
                        _detect_all(conn)
                        generate_mcp_warnings(conn)
                        # v2-P2: Auto-measure fixes that have enough post-baseline
                        # data. Runs every cycle but dedupes within 6h per fix
                        # so we don't spam fix_measurements with 288 rows/day.
                        _auto_measure_fixes(conn)
                    finally:
                        conn.close()
                except Exception as _e:
                    print(f"[scanner] periodic waste/warning error: {_e}", file=sys.stderr)
            except Exception as e:
                print(f"[scanner] Periodic scan error: {e}", file=sys.stderr)
            time.sleep(interval_seconds)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return t

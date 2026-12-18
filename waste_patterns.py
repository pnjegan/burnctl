"""Waste pattern detection — burnctl intelligence layer.

Detects five patterns of wasteful Claude Code usage:

  1. FLOUNDERING           — same tool name called >=4 times in a row
                             without any other tool, suggesting Claude
                             is stuck retrying.
  2. REPEATED_READS        — the same file is read via `Read` >=3 times
                             in one session (cache churn, re-fetching).
  3. COST_OUTLIER          — a single session's cost is >3x the 30-day
                             per-project average.
  4. DEEP_CONTEXT_NO_COMPACT — session has >100 turns and zero compaction
                             events (`/compact` never fired).
  5. COST_ANOMALY          — spend-anomaly surface (r1 robust median+MAD
                             outlier / r2 weekly-rate acceleration / r3
                             spend-without-output). SURFACE ONLY: it flags
                             and records evidence; it never pauses, kills,
                             or throttles spend (enforcement is out of scope).

Each detection is UPSERTed into `waste_events` keyed on
(session_id, pattern_type).

This module reads JSONL files directly via the scan_state table — it
does NOT require new columns on the sessions table for tool_use data.
That keeps the waste detection independent of the main ingestion path.
"""

import hashlib
import json
import os
import re
import sqlite3
import statistics
import time
from collections import defaultdict

from db import get_conn, insert_waste_event, clear_waste_events, get_setting, set_setting


# ─── Parameters ──────────────────────────────────────────────────

WASTE_WINDOW_DAYS = 30           # only sessions active in this window are flagged;
                                 # older sessions are history, not current waste.
                                 # (detected_at is stamped at scan time, so without
                                 # this gate every rescan re-stamps months-old
                                 # sessions back into "recent" waste — the
                                 # token-cost-inflation bug, 2026-07-17.)
FLOUNDER_THRESHOLD = 4           # same (tool, input_hash) repeats within the window
FLOUNDER_WINDOW = 50             # repeats must sit within N consecutive tool calls to count
REPEATED_READ_THRESHOLD = 3      # same file read N times in one session
COST_OUTLIER_MULTIPLIER = 3.0    # session cost > Nx project avg
DEEP_TURN_THRESHOLD = 100        # turns in a session

# ─── Cost-anomaly detector (surface-only spend-anomaly flags) ────
# Robust median+MAD is chosen over a plain "Nx median": burnctl's
# per-session cost distribution is bimodal (hundreds of trivial sessions +
# many large ones), so a low multiple over-flags the fat tail — on real
# usage.db, "3x median" flagged 27.8% of sessions. median + 8*MAD with a
# $300 floor isolates the genuine extreme (3.6% on the same history).
# All thresholds tuned against the live usage.db backtest, 2026-06-22.
COST_ANOMALY_WINDOW_DAYS = 7        # r1: trailing window for the baseline
COST_ANOMALY_MIN_BASELINE = 5       # r1: sessions in window before it can fire
COST_ANOMALY_MAD_K = 8.0            # r1: cost > median + K * MAD(window)
COST_ANOMALY_R1_FLOOR = 300.0       # r1: AND absolute session cost >= this ($)
COST_ANOMALY_R2_MULT = 2.0          # r2: week spend > Nx the prior week
COST_ANOMALY_R2_PRIOR_FLOOR = 860.0 # r2: prior week must clear this — stops a
                                    #     quiet-week recovery reading as a spike
# Anthropic's weekly usage window resets Thu 06:00 UTC; this is one such reset
# instant, used only as the modulo anchor for weekly bucketing.
COST_ANOMALY_RESET_ANCHOR = 1750831200
COST_ANOMALY_R3_COST_FLOOR = 20.0   # r3: spend-without-output cost gate ($)
COST_ANOMALY_R3_OUTPUT_FLOOR = 3000 # r3: AND output_tokens strictly below this


# ─── JSONL tool-use extraction ───────────────────────────────────

def _iter_assistant_tool_calls(filepath):
    """Yield (turn_index, tool_name, tool_input_dict) for every tool_use
    block in the assistant messages of a Claude Code JSONL file.

    Claude Code writes one JSON object per line. Assistant messages with
    tool use have shape:

      {"type": "assistant",
       "message": {"role": "assistant",
                   "content": [{"type": "tool_use",
                                "name": "Bash",
                                "input": {"command": "..."}}]}}
    """
    turn = 0
    try:
        with open(filepath, "r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                turn += 1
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
                    name = block.get("name") or ""
                    inp = block.get("input") or {}
                    if isinstance(inp, dict):
                        yield turn, name, inp
    except OSError:
        return


def _file_session_id(filepath):
    """Return the first sessionId/session_id/uuid in the file, or None."""
    try:
        with open(filepath, "r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                sid = obj.get("sessionId") or obj.get("session_id") or obj.get("uuid")
                if sid:
                    return sid
    except OSError:
        return None
    return None


# ─── Pattern detectors ───────────────────────────────────────────

def _attributed_waste(session_cost, redundant_calls, total_calls):
    """Fraction of the session's cost attributable to redundant calls.

    waste_events.token_cost must hold the estimated WASTED cost of the
    pattern, never the whole session cost: every consumer (fix_rules
    savings, insights "wasted", why_limit attr_cost, fix_generator
    "Estimated waste") treats it as waste, and storing the full session
    cost made claimed savings exceed real spend (2026-07-17 bug).
    Always capped at session_cost.
    """
    if session_cost <= 0 or total_calls <= 0 or redundant_calls <= 0:
        return 0.0
    return min(session_cost * (redundant_calls / float(total_calls)), session_cost)


def _input_hash(inp):
    """Short hash of tool input. Used to GROUP identical (tool, input) pairs
    so a run of ≥FLOUNDER_THRESHOLD of them inside a FLOUNDER_WINDOW-wide
    slice can be flagged as floundering.

    IMPORTANT (corrected 2026-04-21): identical-input retries DO flag if
    they repeat densely. Intentional retries that are widely spaced apart
    (>FLOUNDER_WINDOW other tool calls between repeats) stay un-flagged
    because the window check catches spacing, not identity. A TDD loop that
    runs `Bash("npm test")` 5× in quick succession WILL show as floundering
    — that's a correct flag most of the time, and the user can dismiss it.

    Known precision gaps (not fixed here, documented for honesty):
      - whitespace-sensitive: "npm test" != "npm test " produce different hashes
      - dict key-order sensitive (Python 3.7+ preserves insert order)
      - 200-char truncation can collide on inputs with long identical prefixes
    """
    if not inp:
        return ""
    return hashlib.md5(str(inp)[:200].encode()).hexdigest()[:8]


def _detect_floundering(tool_calls):
    """Return (count, detail) for FLOUNDERING — (tool, input_hash) keys that
    repeat >=FLOUNDER_THRESHOLD times within any FLOUNDER_WINDOW-wide slice
    of consecutive tool calls.

    Density-based, not consecutive: real Claude Code sessions interleave
    Reads/Greps/Edits between retries, so the legacy "4 in a row" rule
    never fired (see BURNCTL_AUDIT.md §7 flag 1 — a top session had
    7 repeats of one Bash invocation but longest consecutive run was 1).
    Intentional re-runs stay excluded because identical-input calls that
    are spread widely (>FLOUNDER_WINDOW apart) are not flagged."""
    calls = list(tool_calls)
    positions = defaultdict(list)
    for idx, (turn, name, inp) in enumerate(calls):
        positions[(name, _input_hash(inp))].append((idx, turn, name))

    runs = []
    for _key, occs in positions.items():
        if len(occs) < FLOUNDER_THRESHOLD:
            continue
        for i in range(len(occs) - FLOUNDER_THRESHOLD + 1):
            span = occs[i + FLOUNDER_THRESHOLD - 1][0] - occs[i][0]
            if span < FLOUNDER_WINDOW:
                runs.append({
                    "tool": occs[i][2],
                    "length": len(occs),
                    "start_turn": occs[i][1],
                })
                break
    return len(runs), {"runs": runs, "total_flounder_calls": sum(r["length"] for r in runs)}


def _detect_repeated_reads(tool_calls):
    """Return (count, detail) for REPEATED_READS — files `Read` >=3 times."""
    read_counts = defaultdict(int)
    for _turn, name, inp in tool_calls:
        if name != "Read":
            continue
        file_path = inp.get("file_path") or inp.get("path") or inp.get("filename")
        if not file_path:
            continue
        # Count by full path so two unrelated files sharing a basename in
        # different directories are not collapsed into the same counter.
        read_counts[file_path] += 1
    repeats = {p: c for p, c in read_counts.items() if c >= REPEATED_READ_THRESHOLD}
    # Redact to basename in output — avoid persisting absolute paths that leak
    # FS layout and project names into waste_events.detail_json.
    return len(repeats), {"files": [{"path": os.path.basename(p), "reads": c} for p, c in repeats.items()]}


# ─── BAD_COMPACT detection (v2-F3) ───────────────────────────────
#
# A "bad compact" is a compact event where the next 1–3 user messages
# reference context that was almost certainly summarised away. We proxy
# this by regex-matching the user text for referential pronouns,
# temporal references, and callbacks to conversation history.

_BAD_COMPACT_SIGNALS = (
    (r"\bthat file\b|\bthe file\b|\bthe one\b", "file_reference"),
    (r"\bwe were\b|\bwe just\b|\bbefore\b|\bearlier\b", "temporal_reference"),
    (r"\bthe error\b|\bit returned\b|\bthe output\b", "output_reference"),
    (r"\blike we discussed\b|\bas you said\b|\byou mentioned\b", "conversation_reference"),
    (r"\bremember\b|\bwe decided\b|\bwe agreed\b", "memory_reference"),
)

_BAD_COMPACT_MIN_CONTEXT_PCT = 60
_BAD_COMPACT_MAX_CANDIDATES = 50
_BAD_COMPACT_LOOKAHEAD = 3
_BAD_COMPACT_MIN_SIGNALS = 2


def _parse_ts(raw):
    """Minimal ISO/epoch timestamp parser (mirrors scanner.parse_timestamp).
    Local copy to avoid importing scanner (would create a circular import)."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return int(raw)
    if not isinstance(raw, str) or not raw:
        return None
    try:
        clean = raw.replace("Z", "").replace("+00:00", "")
        if "." in clean:
            clean = clean.split(".")[0]
        if "T" in clean:
            from datetime import datetime, timezone
            dt = datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S")
            return int(dt.replace(tzinfo=timezone.utc).timestamp())
    except Exception:
        pass
    return None


def _extract_user_text(obj):
    """Plain-text contents of a user message (empty string if not a user
    message or if content is non-text like a tool_result)."""
    if obj.get("type") != "user":
        return ""
    msg = obj.get("message") or {}
    if not isinstance(msg, dict):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            # Text blocks: direct user prose
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                parts.append(block["text"])
            # tool_result blocks are NOT the user's words — skip
        return "\n".join(parts)
    return ""


def _iter_jsonl(filepath):
    """Yield parsed JSONL objects. Ignores bad lines / I/O errors."""
    try:
        with open(filepath, "r", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return


def detect_bad_compacts(conn, project=None, days=30):
    """Return a list of bad-compact event dicts for the given project (or all
    projects if None). Never raises; returns [] on empty/error."""
    try:
        since = int(time.time()) - (days * 86400)
        sql = ("SELECT session_id, project, timestamp, context_pct_at_event, event_metadata "
               "FROM lifecycle_events "
               "WHERE event_type = 'compact' "
               "  AND context_pct_at_event > ? "
               "  AND timestamp >= ?")
        params = [_BAD_COMPACT_MIN_CONTEXT_PCT, since]
        if project:
            sql += " AND project = ?"
            params.append(project)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(_BAD_COMPACT_MAX_CANDIDATES)
        compacts = conn.execute(sql, params).fetchall()
    except Exception:
        return []

    if not compacts:
        return []

    compiled = [(re.compile(pat, re.IGNORECASE), label)
                for pat, label in _BAD_COMPACT_SIGNALS]
    results = []

    for c in compacts:
        sid = c["session_id"]
        proj = c["project"]
        compact_ts = c["timestamp"]
        compact_pct = c["context_pct_at_event"]

        # Resolve the JSONL file for this session. sessions.source_path is
        # populated by scanner for every row of the session.
        try:
            fp_row = conn.execute(
                "SELECT source_path FROM sessions "
                "WHERE session_id = ? AND source_path IS NOT NULL AND source_path != '' "
                "LIMIT 1",
                (sid,),
            ).fetchone()
        except Exception:
            continue
        if not fp_row or not fp_row[0] or not os.path.isfile(fp_row[0]):
            continue
        filepath = fp_row[0]

        user_msgs = []
        for obj in _iter_jsonl(filepath):
            if obj.get("type") != "user":
                continue
            ts = _parse_ts(obj.get("timestamp") or obj.get("ts"))
            if ts is None or ts <= compact_ts:
                continue
            text = _extract_user_text(obj)
            if not text or not text.strip():
                continue
            user_msgs.append((ts, text))
            if len(user_msgs) >= _BAD_COMPACT_LOOKAHEAD:
                break

        if not user_msgs:
            continue

        combined = "\n".join(m[1] for m in user_msgs)
        signals_found = [label for rx, label in compiled if rx.search(combined)]
        if len(signals_found) < _BAD_COMPACT_MIN_SIGNALS:
            continue

        severity = "high" if len(signals_found) >= 3 else "medium"
        results.append({
            "session_id": sid,
            "project": proj,
            "compact_timestamp": compact_ts,
            "context_pct_at_compact": compact_pct,
            "signals_found": signals_found,
            "sample_message": user_msgs[0][1][:200],
            "severity": severity,
        })

    return results


# ─── Main detection pass ─────────────────────────────────────────

def _normalize_session_waste(conn):
    """Cap each session's total attributed waste at its real spend.

    Runs after every detect_all pass. No-op for sessions already within
    bounds (a second pass over scaled rows changes nothing).
    """
    rows = conn.execute(
        "SELECT w.session_id, SUM(w.token_cost) AS waste, "
        "       (SELECT COALESCE(SUM(s.cost_usd), 0) FROM sessions s "
        "         WHERE s.session_id = w.session_id) AS cost "
        "FROM waste_events w GROUP BY w.session_id"
    ).fetchall()
    for r in rows:
        waste = r["waste"] or 0
        cost = r["cost"] or 0
        if waste > cost and waste > 0:
            conn.execute(
                "UPDATE waste_events SET token_cost = token_cost * ? "
                "WHERE session_id = ?",
                (cost / waste, r["session_id"]),
            )


def _detect_cost_anomalies(conn):
    """Spend-anomaly detector — SURFACE ONLY (flags + evidence, never enforces).

    Flags a session when ANY of:
      r1  session cost > median + COST_ANOMALY_MAD_K * MAD of session costs in
          the trailing COST_ANOMALY_WINDOW_DAYS, AND cost >= COST_ANOMALY_R1_FLOOR.
          Robust median+MAD because a plain "Nx median" over-flags burnctl's
          bimodal cost distribution.
      r2  a weekly window's spend > COST_ANOMALY_R2_MULT x the prior week
          (Anthropic Thu-06:00-UTC reset cadence), with the prior week above
          COST_ANOMALY_R2_PRIOR_FLOOR so a recovery from a quiet week is not a
          spike. Attributed to that week's single most expensive session.
      r3  cost >= COST_ANOMALY_R3_COST_FLOOR AND output_tokens <
          COST_ANOMALY_R3_OUTPUT_FLOOR — spend-without-output, the stuck-loop
          signature (GH #57719). A forward guard; may match nothing on clean data.

    Returns (flags, insufficient_baseline) where `flags` is a list of dicts
    ready for insert_waste_event. A session hit by several rules yields ONE flag
    (waste_events UPSERTs on (session_id, pattern_type)); `detail.rules` records
    every rule that fired with its numbers. `insufficient_baseline` counts the
    sessions r1 could not judge for lack of trailing history — reported, not flagged.

    Read-only against the sessions table; writes nothing itself.
    """
    rows = conn.execute(
        "SELECT session_id, project, account, "
        "       COALESCE(SUM(cost_usd), 0) AS cost, "
        "       COALESCE(SUM(output_tokens), 0) AS out_tok, "
        "       COUNT(*) AS turns, MIN(timestamp) AS t0, "
        "       MAX(timestamp) AS t1 "
        "FROM sessions GROUP BY session_id"
    ).fetchall()
    S = [dict(r) for r in rows]
    S.sort(key=lambda x: x["t0"] or 0)

    fired = {}  # session_id -> {"s": session, "rules": {rule: evidence}}

    def _mark(s, rule, evidence):
        fired.setdefault(s["session_id"], {"s": s, "rules": {}})["rules"][rule] = evidence

    # ── r1: robust median+MAD over the trailing window ──
    win = COST_ANOMALY_WINDOW_DAYS * 86400
    insufficient_baseline = 0
    for s in S:
        if s["t0"] is None:
            insufficient_baseline += 1
            continue
        base = [x["cost"] for x in S
                if x["t0"] is not None and s["t0"] - win <= x["t0"] < s["t0"]]
        if len(base) < COST_ANOMALY_MIN_BASELINE:
            insufficient_baseline += 1
            continue
        med = statistics.median(base)
        mad = statistics.median([abs(x - med) for x in base]) or 1e-9
        robust = (s["cost"] - med) / mad
        if robust > COST_ANOMALY_MAD_K and s["cost"] >= COST_ANOMALY_R1_FLOOR:
            _mark(s, "r1_robust_outlier", {
                "cost": round(s["cost"], 2),
                "median_window": round(med, 2),
                "mad": round(mad, 2),
                "robust_score": round(robust, 1),
                "baseline_n": len(base),
            })

    # ── r2: weekly spend vs prior week (Thu-06:00-UTC reset cadence) ──
    wk = defaultdict(list)
    for s in S:
        if s["t0"] is not None:
            wk[(s["t0"] - COST_ANOMALY_RESET_ANCHOR) // 604800].append(s)
    for w in sorted(wk):
        if w - 1 not in wk:
            continue
        cur = sum(x["cost"] for x in wk[w])
        prev = sum(x["cost"] for x in wk[w - 1])
        if prev < COST_ANOMALY_R2_PRIOR_FLOOR:
            continue  # quiet prior week — too little base to call this a spike
        if cur > COST_ANOMALY_R2_MULT * prev:
            top = max(wk[w], key=lambda x: x["cost"])
            _mark(top, "r2_weekly_acceleration", {
                "week_cost": round(cur, 2),
                "prior_week_cost": round(prev, 2),
                "ratio": round(cur / prev, 2),
            })

    # ── r3: spend-without-output (stuck-loop guard, GH #57719) ──
    for s in S:
        if (s["cost"] >= COST_ANOMALY_R3_COST_FLOOR
                and s["out_tok"] < COST_ANOMALY_R3_OUTPUT_FLOOR):
            _mark(s, "r3_spend_without_output", {
                "cost": round(s["cost"], 2),
                "output_tokens": s["out_tok"],
            })

    flags = []
    for sid, rec in fired.items():
        s, rules = rec["s"], rec["rules"]
        # red for the genuine-anomaly rules; amber when only the weekly-rate fired
        severity = "red" if ("r1_robust_outlier" in rules
                             or "r3_spend_without_output" in rules) else "amber"
        flags.append({
            "session_id": sid,
            "project": s["project"],
            "account": s["account"],
            "severity": severity,
            "turns": s["turns"] or 0,
            "cost": s["cost"],
            "t1": s.get("t1"),
            "detail": {"detector": "cost_anomaly", "rules": rules},
        })
    return flags, insufficient_baseline


# One transcript's rows. Callers append the source_path predicate.
_TRANSCRIPT_INFO_SQL = (
    "SELECT project, account, "
    "       COALESCE(SUM(cost_usd), 0) AS cost, "
    "       COUNT(*) AS turns, "
    "       MAX(is_subagent) AS is_sub, "
    "       MAX(timestamp) AS t1 "
    "FROM sessions WHERE session_id = ? "
)


def detect_all(conn=None):
    """Run every detector against the latest scan and refresh waste_events.

    Returns a dict with per-pattern counts for logging.
    """
    should_close = False
    if conn is None:
        conn = get_conn()
        should_close = True

    # Incremental: only reprocess sessions newer than last waste scan
    last_waste_scan = get_setting(conn, "last_waste_scan")
    last_waste_ts = int(last_waste_scan) if last_waste_scan else 0

    # Only clear waste events on full re-scan (first run or reset)
    if last_waste_ts == 0:
        clear_waste_events(conn)

    # ── 1 & 2: per-file detectors (FLOUNDERING, REPEATED_READS) ──
    if last_waste_ts > 0:
        file_rows = conn.execute(
            "SELECT file_path FROM scan_state WHERE last_scanned >= ? ORDER BY file_path",
            (last_waste_ts,),
        ).fetchall()
    else:
        file_rows = conn.execute("SELECT file_path FROM scan_state ORDER BY file_path").fetchall()
    flounder_count = 0
    repeated_count = 0
    window_cutoff = int(time.time()) - WASTE_WINDOW_DAYS * 86400

    for r in file_rows:
        filepath = r[0]
        if not os.path.isfile(filepath):
            continue
        sid = _file_session_id(filepath)
        if not sid:
            continue

        # Look up project/account/cost from sessions table. Exclude
        # subagent transcripts — their waste belongs to the parent's
        # accounting, not the project they happen to be running under.
        #
        # Keyed on (session_id, source_path), not session_id alone: a
        # sub-agent JSONL carries its PARENT's session_id, so the bare key
        # spans the parent and every sub-agent under it. MAX(is_subagent)
        # over that was 1 for the parent's own transcript, which skipped
        # every session that had delegated anything; SUM(cost_usd) over it
        # would have charged the parent's redundant calls against the
        # sub-agents' spend as well.
        info = conn.execute(
            _TRANSCRIPT_INFO_SQL + "AND source_path = ?", (sid, filepath),
        ).fetchone()
        if not info or not info["project"]:
            # No row names this transcript. Rows written before source_path
            # was recorded carry NULL/'' there; fall back to those, and only
            # those — never to a sibling transcript's rows.
            info = conn.execute(
                _TRANSCRIPT_INFO_SQL
                + "AND (source_path IS NULL OR source_path = '')", (sid,),
            ).fetchone()
        if not info or not info["project"]:
            continue
        if info["is_sub"] == 1:
            continue  # subagent transcript — skip
        if (info["t1"] or 0) < window_cutoff:
            continue  # inactive >WASTE_WINDOW_DAYS — history, not current waste
        project, account = info["project"], info["account"]
        session_cost = info["cost"] or 0
        turn_count = info["turns"] or 0

        tool_calls = list(_iter_assistant_tool_calls(filepath))
        if not tool_calls:
            continue

        # FLOUNDERING — waste = the redundant retries (all repeats past the
        # first attempt of each run), as a fraction of the session's calls.
        n_flounder, flounder_detail = _detect_floundering(tool_calls)
        if n_flounder > 0:
            severity = "red" if n_flounder >= 2 else "amber"
            redundant = max(flounder_detail["total_flounder_calls"] - n_flounder, 0)
            waste = _attributed_waste(session_cost, redundant, len(tool_calls))
            flounder_detail["attributed_waste_usd"] = round(waste, 4)
            insert_waste_event(
                conn, sid, project, account, "floundering", severity,
                turn_count, waste, flounder_detail,
            )
            flounder_count += 1

        # REPEATED_READS — waste = the redundant re-reads (every read of a
        # file past its first), as a fraction of the session's calls.
        n_rep, rep_detail = _detect_repeated_reads(tool_calls)
        if n_rep > 0:
            severity = "amber"
            redundant = sum(f["reads"] - 1 for f in rep_detail["files"])
            waste = _attributed_waste(session_cost, redundant, len(tool_calls))
            rep_detail["attributed_waste_usd"] = round(waste, 4)
            insert_waste_event(
                conn, sid, project, account, "repeated_reads", severity,
                turn_count, waste, rep_detail,
            )
            repeated_count += 1

    # ── 3: COST_OUTLIER — sessions whose cost is >3x project 30d avg ──
    #
    # Minimum-sample guard (added 2026-04-21): require the project to have
    # at least COST_OUTLIER_MIN_SESSIONS distinct sessions in the 30d window
    # before ANY outlier can fire. A project with 3-4 sessions has too
    # little signal — one oddly-cheap session drags the avg down, the next
    # normal session is mechanically "3x the avg" and we flag garbage.
    COST_OUTLIER_MIN_SESSIONS = 10
    outlier_count = 0
    proj_avgs = {
        r[0]: (r[1] or 0) for r in conn.execute(
            "SELECT project, AVG(session_cost) FROM "
            "(SELECT project, session_id, SUM(cost_usd) AS session_cost "
            " FROM sessions "
            " WHERE timestamp >= strftime('%s','now') - 30*86400 "
            " GROUP BY project, session_id) "
            "GROUP BY project "
            "HAVING COUNT(DISTINCT session_id) >= ?"
        , (COST_OUTLIER_MIN_SESSIONS,)).fetchall()
    }
    session_totals = conn.execute(
        "SELECT session_id, project, account, "
        "       SUM(cost_usd) AS cost, COUNT(*) AS turns "
        "FROM sessions "
        "WHERE timestamp >= strftime('%s','now') - 30*86400 "
        "GROUP BY session_id, project, account"
    ).fetchall()
    for s in session_totals:
        avg = proj_avgs.get(s["project"], 0)
        if avg <= 0:
            continue
        if (s["cost"] or 0) > avg * COST_OUTLIER_MULTIPLIER:
            # Waste = the excess over a typical session for this project,
            # NOT the whole session cost (an average-priced session would
            # not have been flagged, so only the excess is savable).
            excess = min(max((s["cost"] or 0) - avg, 0.0), s["cost"] or 0)
            insert_waste_event(
                conn, s["session_id"], s["project"], s["account"],
                "cost_outlier", "amber", s["turns"], excess,
                {"session_cost": round(s["cost"], 4),
                 "project_avg": round(avg, 4),
                 "multiplier": round(s["cost"] / avg, 1),
                 "attributed_waste_usd": round(excess, 4)},
            )
            outlier_count += 1

    # ── 4: DEEP_CONTEXT_NO_COMPACT — >100 turns with zero compaction ──
    # Windowed like cost_outlier: without the timestamp gate this scanned
    # ALL history and every rescan re-stamped months-old sessions into the
    # "recent" waste window via detected_at (token-cost-inflation bug).
    deep_count = 0
    deep_sessions = conn.execute(
        "SELECT session_id, project, account, COUNT(*) AS turns, "
        "       SUM(cost_usd) AS cost, MAX(compaction_detected) AS any_compact "
        "FROM sessions "
        "WHERE timestamp >= ? "
        "GROUP BY session_id "
        "HAVING turns > ? AND any_compact = 0",
        (window_cutoff, DEEP_TURN_THRESHOLD),
    ).fetchall()
    for s in deep_sessions:
        # Waste = cost of the turns past the compaction threshold — the deep
        # tail that carried uncompacted context — not the whole session.
        cost = s["cost"] or 0
        excess_turns = max(s["turns"] - DEEP_TURN_THRESHOLD, 0)
        waste = _attributed_waste(cost, excess_turns, s["turns"])
        insert_waste_event(
            conn, s["session_id"], s["project"], s["account"],
            "deep_no_compact", "amber", s["turns"], waste,
            {"turns": s["turns"], "attributed_waste_usd": round(waste, 4)},
        )
        deep_count += 1

    # ── 5: BAD_COMPACT — compacts followed by "dropped context" user messages ──
    bad_compact_count = 0
    try:
        bad_rows = detect_bad_compacts(conn)
        for bc in bad_rows:
            # Look up account for the session (insert_waste_event needs it)
            acct_row = conn.execute(
                "SELECT account, COUNT(*) AS turns, COALESCE(SUM(cost_usd),0) AS cost "
                "FROM sessions WHERE session_id = ?",
                (bc["session_id"],),
            ).fetchone()
            account = (acct_row["account"] if acct_row and acct_row["account"] else "all")
            turns = acct_row["turns"] if acct_row else 0
            cost = float(acct_row["cost"] or 0) if acct_row else 0.0
            # Waste = spend AFTER the bad compact (the re-established-context
            # tail is where the dropped context bills again), capped at the
            # session's cost — never the whole session.
            post_row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM sessions "
                "WHERE session_id = ? AND timestamp > ?",
                (bc["session_id"], bc["compact_timestamp"]),
            ).fetchone()
            waste = min(float(post_row[0] or 0), cost)
            bc["attributed_waste_usd"] = round(waste, 4)
            insert_waste_event(
                conn, bc["session_id"], bc["project"], account,
                "bad_compact", bc["severity"], turns, waste, bc,
            )
            bad_compact_count += 1
    except Exception as e:
        print(f"[waste_patterns] bad_compact detection error: {e}", file=__import__("sys").stderr)

    # ── 5b: RERUN_AFTER_COMPACTION — the same subagent spawn re-issued after
    #        an auto-compaction dropped its first result. See rerun_audit.py for
    #        what is observed and what is inferred; the cost is measured from
    #        the subagent transcript, not from sessions.cost_usd, because a
    #        subagent's rows share the parent's session_id and cannot be split
    #        out by that key. ──
    rerun_count = 0
    try:
        from rerun_audit import scan_for_reruns
        for ev in scan_for_reruns(days=WASTE_WINDOW_DAYS):
            acct_row = conn.execute(
                "SELECT account, project, COUNT(*) AS turns "
                "FROM sessions WHERE session_id = ?",
                (ev["session_id"],),
            ).fetchone()
            if not acct_row or not acct_row["project"]:
                continue   # session not scanned into the DB -- nothing to attach to
            account = acct_row["account"] or "all"
            # None stays None: an unpriceable re-run cost is unknown, not 0.
            waste = ev["duplicate_cost_usd"]
            if waste is not None:
                waste = round(float(waste), 4)
            insert_waste_event(
                conn, ev["session_id"], acct_row["project"], account,
                "rerun_after_compaction",
                "high" if ev["issues"] > 2 else "medium",
                acct_row["turns"] or 0, waste,
                # The prompt is never stored -- only its fingerprint. See
                # rerun_audit.spawn_fingerprint.
                {k: ev[k] for k in (
                    "fingerprint", "issues", "compactions_between",
                    "dropped_tokens", "compaction_trigger", "duplicate_tokens",
                    "attribution", "cost_partial", "earlier_outcomes",
                    # Both the per-session and the corpus-wide control count:
                    # storing only the global one against a per-session row
                    # invited reading a corpus figure as this session's.
                    "control_repeats_without_compaction",
                    "control_repeats_total", "retries_excluded_total")},
            )
            rerun_count += 1
    except Exception as e:
        print(f"[waste_patterns] rerun_after_compaction detection error: {e}",
              file=__import__("sys").stderr)

    # ── 6: COST_ANOMALY — spend-anomaly surface (r1 robust-outlier /
    #        r2 weekly-acceleration / r3 spend-without-output). SURFACE ONLY:
    #        writes a flag + its evidence, never pauses/kills/throttles spend. ──
    cost_anomaly_count = 0
    cost_anomaly_insufficient = 0
    try:
        ca_flags, cost_anomaly_insufficient = _detect_cost_anomalies(conn)
        for f in ca_flags:
            if (f.get("t1") or 0) < window_cutoff:
                continue  # inactive >WASTE_WINDOW_DAYS — history, not current waste
            # Waste = the anomalous EXCESS, not the whole session: excess over
            # the robust baseline (r1), excess over the allowed weekly rate
            # (r2), or the full spend only when it produced no output (r3).
            rules = f["detail"].get("rules", {})
            waste = 0.0
            if "r1_robust_outlier" in rules:
                waste = max(waste, f["cost"] - rules["r1_robust_outlier"]["median_window"])
            if "r2_weekly_acceleration" in rules:
                ev = rules["r2_weekly_acceleration"]
                waste = max(waste, ev["week_cost"] - COST_ANOMALY_R2_MULT * ev["prior_week_cost"])
            if "r3_spend_without_output" in rules:
                waste = f["cost"]  # spend with no output — the whole spend is waste
            waste = min(max(waste, 0.0), f["cost"])
            f["detail"]["attributed_waste_usd"] = round(waste, 4)
            insert_waste_event(
                conn, f["session_id"], f["project"], f["account"],
                "cost_anomaly", f["severity"], f["turns"], waste, f["detail"],
            )
            cost_anomaly_count += 1
    except Exception as e:
        print(f"[waste_patterns] cost_anomaly detection error: {e}", file=__import__("sys").stderr)

    # ── Self-heal: evict waste rows for sessions inactive beyond the
    #    window. detect_all never re-detects those (the window gates all
    #    detectors), so rows left behind by an earlier pass — or written by
    #    a STALE PROCESS still running pre-window code (the 2026-07-17
    #    follow-up bug: the pm2 dashboard's 5-min periodic scan, 9 days of
    #    uptime, old module tree in memory) — would otherwise sit in the
    #    "recent" waste window forever via their detected_at stamp. True
    #    orphans (no sessions rows at all, e.g. mcp_reported_*) are kept;
    #    _normalize_session_waste zeroes their cost instead. ──
    conn.execute(
        "DELETE FROM waste_events WHERE session_id IN ("
        "  SELECT w.session_id FROM waste_events w"
        "  JOIN sessions s ON s.session_id = w.session_id"
        "  GROUP BY w.session_id"
        "  HAVING MAX(s.timestamp) < ?)",
        (window_cutoff,),
    )

    # ── Invariant: a session cannot waste more than it spent. Individual
    #    attributions are each capped at session cost, but PATTERNS OVERLAP
    #    (the same dollars can be both "outlier excess" and "spend without
    #    output"), so the per-session SUM can still exceed the session's real
    #    cost. Scale each offending session's rows down proportionally so
    #    SUM(token_cost) == session cost. Orphan waste rows (session gone
    #    from sessions table) zero out — their cost basis no longer exists.
    _normalize_session_waste(conn)

    # Record scan timestamp for incremental next run
    set_setting(conn, "last_waste_scan", str(int(time.time())))
    conn.commit()

    summary = {
        "floundering": flounder_count,
        "repeated_reads": repeated_count,
        "cost_outliers": outlier_count,
        "deep_no_compact": deep_count,
        "bad_compacts": bad_compact_count,
        "cost_anomalies": cost_anomaly_count,
        "cost_anomaly_insufficient_baseline": cost_anomaly_insufficient,
    }

    if should_close:
        conn.close()
    return summary


def waste_summary_by_project(conn, days=7):
    """Aggregate waste_events by project for the last N days. Used by
    analyzer.full_analysis → /api/data → dashboard UI."""
    since = int(__import__("time").time()) - (days * 86400)
    rows = conn.execute(
        "SELECT project, pattern_type, COUNT(*) AS n, "
        "       SUM(token_cost) AS cost "
        "FROM waste_events WHERE detected_at >= ? "
        "GROUP BY project, pattern_type",
        (since,),
    ).fetchall()
    result = defaultdict(lambda: {
        "floundering_sessions": 0,
        "repeated_read_sessions": 0,
        "cost_outliers": 0,
        "cost_anomalies": 0,
        "deep_no_compact": 0,
        "bad_compacts": 0,
        "bad_compact_severity": None,
        "total_waste_cost_est": 0.0,
    })
    # Severity needs a second pass — compute max severity per project
    sev_rows = conn.execute(
        "SELECT project, MAX(CASE severity WHEN 'high' THEN 3 WHEN 'red' THEN 3 "
        "                              WHEN 'medium' THEN 2 WHEN 'amber' THEN 2 ELSE 1 END) AS s "
        "FROM waste_events WHERE pattern_type='bad_compact' AND detected_at >= ? "
        "GROUP BY project",
        (since,),
    ).fetchall()
    sev_by_proj = {r["project"] or "Other": r["s"] for r in sev_rows}

    for r in rows:
        proj = r["project"] or "Other"
        pt = r["pattern_type"]
        n = r["n"] or 0
        cost = r["cost"] or 0
        if pt == "floundering":
            result[proj]["floundering_sessions"] = n
            result[proj]["total_waste_cost_est"] += cost
        elif pt == "repeated_reads":
            result[proj]["repeated_read_sessions"] = n
        elif pt == "cost_outlier":
            result[proj]["cost_outliers"] = n
        elif pt == "cost_anomaly":
            result[proj]["cost_anomalies"] = n
            result[proj]["total_waste_cost_est"] += cost
        elif pt == "deep_no_compact":
            result[proj]["deep_no_compact"] = n
        elif pt == "bad_compact":
            result[proj]["bad_compacts"] = n
            s = sev_by_proj.get(proj, 1)
            result[proj]["bad_compact_severity"] = "high" if s >= 3 else ("medium" if s == 2 else "low")
    return {p: dict(v) for p, v in result.items()}

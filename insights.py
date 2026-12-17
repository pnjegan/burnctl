"""Insights engine — runs after every scan, generates actionable insights."""

import json
import os
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from collections import defaultdict

from config import MODEL_PRICING, COST_TARGETS
from db import (
    get_conn, insert_insight, get_insights, get_accounts_config, get_project_map_config,
    get_baseline_readings, get_latest_baseline, get_previous_baseline,
)
from analyzer import (
    account_metrics, window_metrics, project_metrics,
    compaction_metrics, model_rightsizing,
)


# Debounce cadences for _insight_exists_recent — env-overridable for testing
# and tuning. Each constant names the cadence intent (BUDGET / SESSION / DAILY
# / STRUCTURAL / WEEKLY) so call sites read by purpose, not by raw hour count.
DEBOUNCE_BUDGET_HOURS = int(os.environ.get("BURNCTL_DEBOUNCE_BUDGET_HOURS", "6"))
DEBOUNCE_SESSION_HOURS = int(os.environ.get("BURNCTL_DEBOUNCE_SESSION_HOURS", "12"))
DEBOUNCE_DAILY_HOURS = int(os.environ.get("BURNCTL_DEBOUNCE_DAILY_HOURS", "24"))
DEBOUNCE_STRUCTURAL_HOURS = int(os.environ.get("BURNCTL_DEBOUNCE_STRUCTURAL_HOURS", "48"))
DEBOUNCE_WEEKLY_HOURS = int(os.environ.get("BURNCTL_DEBOUNCE_WEEKLY_HOURS", "168"))

# Cleanup TTL for _clear_stale_insights — distinct intent from debounce
# (drops stale rows; not a re-fire window). Numeric value coincides with
# DEBOUNCE_DAILY_HOURS today but the two should remain tunable independently.
INSIGHT_STALE_TTL_HOURS = int(os.environ.get("BURNCTL_INSIGHT_STALE_TTL_HOURS", "24"))


def _now():
    return int(time.time())


def _days_ago(n):
    return _now() - (n * 86400)


def _fetch_rows(conn, account=None, since=None):
    sql = "SELECT * FROM sessions WHERE 1=1"
    params = []
    if account and account != "all":
        sql += " AND account = ?"
        params.append(account)
    if since:
        sql += " AND timestamp >= ?"
        params.append(since)
    return conn.execute(sql, params).fetchall()


def _clear_stale_insights(conn, max_age_hours=INSIGHT_STALE_TTL_HOURS):
    cutoff = _now() - (max_age_hours * 3600)
    conn.execute("DELETE FROM insights WHERE dismissed = 0 AND created_at < ?", (cutoff,))
    conn.commit()


def _insight_exists_recent(conn, insight_type, project, hours=DEBOUNCE_SESSION_HOURS):
    # DEBOUNCE_SESSION_HOURS is the default debounce window. Other cadences
    # (BUDGET / DAILY / STRUCTURAL / WEEKLY) are passed explicitly by callers.
    cutoff = _now() - (hours * 3600)
    row = conn.execute(
        "SELECT COUNT(*) FROM insights WHERE insight_type = ? AND project = ? AND created_at > ? AND dismissed = 0",
        (insight_type, project, cutoff),
    ).fetchone()
    return row[0] > 0


def generate_insights(conn=None):
    """Run all insight rules. Returns count of new insights generated."""
    should_close = False
    if conn is None:
        conn = get_conn()
        should_close = True
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row

    ACCOUNTS = get_accounts_config(conn)
    PROJECT_MAP = get_project_map_config(conn)

    _clear_stale_insights(conn)
    generated = 0

    # ── 1. MODEL_WASTE ──
    for acct_key in ACCOUNTS:
        rs = model_rightsizing(conn, acct_key)
        for s in rs:
            if _insight_exists_recent(conn, "model_waste", s["project"]):
                continue
            msg = (
                f"{s['project']} uses Opus but avg response is {s['avg_output_tokens']} tokens "
                f"— Sonnet saves ~${s['monthly_savings']:.2f}/mo"
            )
            detail = json.dumps({"avg_output": s["avg_output_tokens"], "savings": s["monthly_savings"]})
            insert_insight(conn, acct_key, s["project"], "model_waste", msg, detail)
            generated += 1

    # ── 2. CACHE_SPIKE ──
    rows_7d = _fetch_rows(conn, since=_days_ago(7))
    rows_24h = _fetch_rows(conn, since=_days_ago(1))

    project_cache_7d = defaultdict(int)
    for r in rows_7d:
        project_cache_7d[r["project"]] += r["cache_creation_tokens"]

    project_cache_24h = defaultdict(int)
    for r in rows_24h:
        project_cache_24h[r["project"]] += r["cache_creation_tokens"]

    for p, cache_24h in project_cache_24h.items():
        avg_daily = project_cache_7d.get(p, 0) / 7
        if avg_daily > 0 and cache_24h > avg_daily * 3:
            if _insight_exists_recent(conn, "cache_spike", p):
                continue
            ratio = round(cache_24h / avg_daily, 1)
            acct = "personal_max"
            for proj_name, info in PROJECT_MAP.items():
                if proj_name == p:
                    acct = info["account"]
                    break
            msg = f"{p} cache creation spiked {ratio}x — possible CLAUDE.md reload bug"
            detail = json.dumps({"ratio": ratio, "cache_24h": cache_24h, "avg_daily": round(avg_daily)})
            insert_insight(conn, acct, p, "cache_spike", msg, detail)
            generated += 1

    # ── 3. COMPACTION_GAP ──
    for acct_key in ACCOUNTS:
        comp = compaction_metrics(conn, acct_key)
        if comp["sessions_needing_compact"] > 0:
            if _insight_exists_recent(conn, "compaction_gap", acct_key):
                continue
            n = comp["sessions_needing_compact"]
            msg = f"{n} sessions this week hit 80% context with no /compact — risk of context rot"
            detail = json.dumps({"sessions_needing_compact": n})
            insert_insight(conn, acct_key, acct_key, "compaction_gap", msg, detail)
            generated += 1

    # ── 4. COST_TARGET_HIT ──
    projs = project_metrics(conn)
    for pm in projs:
        target = COST_TARGETS.get(pm["name"])
        if target and pm["avg_cost_per_session"] <= target and pm["avg_cost_per_session"] > 0:
            if _insight_exists_recent(conn, "cost_target", pm["name"]):
                continue
            msg = f"{pm['name']} hit ${target:.2f}/file target — avg ${pm['avg_cost_per_session']:.4f}/session"
            detail = json.dumps({"target": target, "actual": pm["avg_cost_per_session"]})
            insert_insight(conn, pm["account"], pm["name"], "cost_target", msg, detail)
            generated += 1

    # ── 5. WINDOW_RISK ──
    for acct_key in ACCOUNTS:
        wm = window_metrics(conn, acct_key)
        if wm["minutes_to_limit"] is not None and wm["minutes_to_limit"] < 60:
            if _insight_exists_recent(conn, "window_risk", acct_key):
                continue
            label = ACCOUNTS[acct_key]["label"]
            pct = wm["window_pct"]
            predicted = ""
            if wm["predicted_limit_time"]:
                predicted = datetime.fromtimestamp(
                    wm["predicted_limit_time"], tz=timezone.utc
                ).strftime("%H:%M UTC")
            msg = f"{label} window at {pct:.0f}% — exhaust predicted at {predicted}"
            detail = json.dumps({"pct": pct, "minutes_left": wm["minutes_to_limit"]})
            insert_insight(conn, acct_key, acct_key, "window_risk", msg, detail)
            generated += 1

    # ── 6. ROI_MILESTONE ──
    for acct_key, acct_info in ACCOUNTS.items():
        am = account_metrics(conn, acct_key)
        roi = am.get("subscription_roi", 0)
        for threshold in [10, 5, 2]:
            if roi >= threshold:
                milestone_key = f"roi_{threshold}x"
                if _insight_exists_recent(conn, "roi_milestone", f"{acct_key}_{milestone_key}", hours=DEBOUNCE_WEEKLY_HOURS):
                    break
                label = acct_info["label"]
                plan_cost = acct_info.get("monthly_cost_usd", 0)
                api_equiv = round(roi * plan_cost, 0)
                msg = f"{label} ROI crossed {threshold}x this month — ${api_equiv:.0f} API equiv on ${plan_cost} plan"
                detail = json.dumps({"roi": roi, "threshold": threshold, "api_equiv": api_equiv})
                insert_insight(conn, acct_key, f"{acct_key}_{milestone_key}", "roi_milestone", msg, detail)
                generated += 1
                break

    # ── 7. HEAVY_DAY_PATTERN ──
    for acct_key in ACCOUNTS:
        rows_30d_acct = _fetch_rows(conn, acct_key, _days_ago(30))
        day_sessions = defaultdict(lambda: defaultdict(int))
        for r in rows_30d_acct:
            dow = datetime.fromtimestamp(r["timestamp"], tz=timezone.utc).strftime("%A")
            day_sessions[dow][r["project"]] += 1

        if day_sessions:
            heaviest = max(day_sessions.items(), key=lambda x: sum(x[1].values()))
            day_name = heaviest[0]
            total = sum(heaviest[1].values())
            avg_day = sum(sum(v.values()) for v in day_sessions.values()) / len(day_sessions)
            if total > avg_day * 1.5:
                top_project = max(heaviest[1].items(), key=lambda x: x[1])[0]
                if not _insight_exists_recent(conn, "heavy_day", f"{acct_key}_{day_name}", hours=DEBOUNCE_WEEKLY_HOURS):
                    label = ACCOUNTS[acct_key]["label"]
                    msg = f"{day_name}s are your heaviest Claude day — {top_project} pattern"
                    detail = json.dumps({"day": day_name, "sessions": total, "top_project": top_project})
                    insert_insight(conn, acct_key, f"{acct_key}_{day_name}", "heavy_day", msg, detail)
                    generated += 1

    # ── 8. BEST_WINDOW ──
    for acct_key in ACCOUNTS:
        rows_7d_acct = _fetch_rows(conn, acct_key, _days_ago(7))
        hour_tokens = defaultdict(int)
        for r in rows_7d_acct:
            h = datetime.fromtimestamp(r["timestamp"], tz=timezone.utc).hour
            hour_tokens[h] += r["input_tokens"] + r["output_tokens"]

        if hour_tokens:
            best_start = 0
            min_usage = float("inf")
            for start_h in range(24):
                block = sum(hour_tokens.get((start_h + i) % 24, 0) for i in range(5))
                if block < min_usage:
                    min_usage = block
                    best_start = start_h

            if not _insight_exists_recent(conn, "best_window", acct_key, hours=DEBOUNCE_WEEKLY_HOURS):
                end_h = (best_start + 5) % 24
                msg = f"Your quietest window is {best_start}:00-{end_h}:00 UTC — ideal for autonomous runs"
                detail = json.dumps({"start_hour": best_start, "end_hour": end_h, "tokens_in_block": min_usage})
                insert_insight(conn, acct_key, acct_key, "best_window", msg, detail)
                generated += 1

    # ── 9. WINDOW_COMBINED_RISK (Code + Browser combined > 80%) ──
    try:
        from db import get_claude_ai_accounts_all, get_latest_claude_ai_snapshot
        browser_accts = get_claude_ai_accounts_all(conn)
        for ba in browser_accts:
            aid = ba["account_id"]
            if ba.get("status") != "active":
                continue
            snap = get_latest_claude_ai_snapshot(conn, aid)
            if not snap:
                continue
            # Get Code window pct
            code_wm = window_metrics(conn, aid)
            code_pct = code_wm.get("window_pct", 0)
            browser_pct = snap.get("pct_used", 0)
            acct_info = ACCOUNTS.get(aid, {})
            limit = acct_info.get("window_token_limit", 1_000_000)
            # Combined estimate (both eat from same window)
            combined_pct = code_pct + browser_pct
            if combined_pct > 80:
                if not _insight_exists_recent(conn, "window_combined_risk", aid):
                    label = acct_info.get("label", aid)
                    msg = f"Combined window (Code + browser) at {combined_pct:.0f}% for {label} — slow down"
                    detail = json.dumps({"code_pct": code_pct, "browser_pct": browser_pct, "combined": combined_pct})
                    insert_insight(conn, aid, aid, "window_combined_risk", msg, detail)
                    generated += 1
    except Exception:
        pass

    # ── 10. SESSION_EXPIRY_WARNING ──
    try:
        for ba in browser_accts:
            aid = ba["account_id"]
            if ba.get("status") == "expired":
                last_polled = ba.get("last_polled", 0) or 0
                if _now() - last_polled > 1800:  # > 30 min stale
                    if not _insight_exists_recent(conn, "session_expiry", aid):
                        label = ACCOUNTS.get(aid, {}).get("label", aid)
                        msg = f"{label} claude.ai session expired — update key in Accounts"
                        insert_insight(conn, aid, aid, "session_expiry", msg, "{}")
                        generated += 1
    except Exception:
        pass

    # ── 11. PRO_MESSAGES_LOW ──
    try:
        for ba in browser_accts:
            aid = ba["account_id"]
            if ba.get("status") != "active" or ba.get("plan") != "pro":
                continue
            snap = get_latest_claude_ai_snapshot(conn, aid)
            if not snap:
                continue
            msgs_used = snap.get("messages_used", 0)
            msgs_limit = snap.get("messages_limit", 0)
            if msgs_limit > 0 and msgs_used / msgs_limit > 0.7:
                if not _insight_exists_recent(conn, "pro_messages_low", aid):
                    label = ACCOUNTS.get(aid, {}).get("label", aid)
                    msg = f"{label} at {msgs_used}/{msgs_limit} messages — consider spacing out conversations"
                    detail = json.dumps({"used": msgs_used, "limit": msgs_limit})
                    insert_insight(conn, aid, aid, "pro_messages_low", msg, detail)
                    generated += 1
    except Exception:
        pass

    # ── 12. SUBAGENT_COST_SPIKE ──
    try:
        from analyzer import subagent_metrics as _subagent_metrics
        sm = _subagent_metrics(conn, "all")
        for proj, s in sm.items():
            if s["subagent_pct_of_total"] > 30 and s["subagent_session_count"] > 0:
                if _insight_exists_recent(conn, "subagent_cost_spike", proj):
                    continue
                pct = s["subagent_pct_of_total"]
                cost = s["subagent_cost_usd"]
                msg = (f"{proj} sub-agents consumed {pct:.0f}% of project cost "
                       f"(${cost:.2f}) — check if orchestration is efficient")
                detail = json.dumps({"pct": pct, "cost": cost,
                                     "sessions": s["subagent_session_count"]})
                # Pick any account for this project (first match)
                acct_row = conn.execute(
                    "SELECT account FROM sessions WHERE project=? LIMIT 1", (proj,)
                ).fetchone()
                acct_key = acct_row["account"] if acct_row else "all"
                insert_insight(conn, acct_key, proj, "subagent_cost_spike", msg, detail)
                generated += 1
    except Exception:
        pass

    # ── 13. FLOUNDERING_DETECTED ──
    try:
        floundering_rows = conn.execute(
            "SELECT project, account, COUNT(*) AS n, SUM(token_cost) AS wasted "
            "FROM waste_events WHERE pattern_type='floundering' "
            "  AND detected_at >= ? "
            "GROUP BY project, account",
            (_days_ago(7),),
        ).fetchall()
        for r in floundering_rows:
            proj = r["project"] or "Other"
            if _insight_exists_recent(conn, "floundering_detected", proj):
                continue
            n = r["n"] or 0
            wasted = r["wasted"] or 0
            msg = (f"{proj} has {n} floundering session{'s' if n != 1 else ''} — "
                   f"Claude stuck retrying the same tool (~${wasted:.2f} at risk)")
            detail = json.dumps({"count": n, "estimated_waste_usd": round(wasted, 4)})
            insert_insight(conn, r["account"] or "all", proj,
                           "floundering_detected", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 13b. BAD_COMPACT_DETECTED (v2-F3) ──
    try:
        bad_rows = conn.execute(
            "SELECT project, account, COUNT(*) AS n "
            "FROM waste_events WHERE pattern_type='bad_compact' "
            "  AND detected_at >= ? "
            "GROUP BY project, account",
            (_days_ago(7),),
        ).fetchall()
        # Deferred import of compact-instruction templates
        try:
            from config import COMPACT_INSTRUCTIONS as _COMPACT_INST
        except Exception:
            _COMPACT_INST = {}
        for r in bad_rows:
            proj = r["project"] or "Other"
            if _insight_exists_recent(conn, "bad_compact_detected", proj, hours=DEBOUNCE_DAILY_HOURS):
                continue
            n = r["n"] or 0
            instr = _COMPACT_INST.get(proj) or _COMPACT_INST.get(
                "default",
                "/compact Focus on: [current task] [key decisions made] [files in scope]",
            )
            msg = (
                f"{proj} has {n} bad compact{'s' if n != 1 else ''} — "
                f"summaries dropped context. Use: {instr}"
            )
            detail = json.dumps({"count": n, "compact_instruction": instr})
            insert_insight(conn, r["account"] or "all", proj,
                           "bad_compact_detected", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 14. DAILY_BUDGET alerts (exceeded + warning) ──
    try:
        from analyzer import daily_budget_metrics as _daily_budget_metrics
        dbm = _daily_budget_metrics(conn, "all")
        for acct_id, b in dbm.items():
            if not b.get("has_budget"):
                continue
            label = ACCOUNTS.get(acct_id, {}).get("label", acct_id)
            cost = b["today_cost"]
            limit = b["budget_usd"]
            pct = b["budget_pct"]
            if cost > limit:
                if not _insight_exists_recent(conn, "budget_exceeded", acct_id, hours=DEBOUNCE_BUDGET_HOURS):
                    over = cost - limit
                    msg = (f"{label} exceeded daily budget — ${cost:.2f} spent vs "
                           f"${limit:.2f} limit (${over:.2f} over). Slow down or switch to Sonnet.")
                    detail = json.dumps({"today_cost": cost, "budget": limit, "over": over})
                    insert_insight(conn, acct_id, acct_id, "budget_exceeded", msg, detail)
                    generated += 1
            elif pct > 80:
                if not _insight_exists_recent(conn, "budget_warning", acct_id, hours=DEBOUNCE_BUDGET_HOURS):
                    proj_daily = b["projected_daily"]
                    msg = (f"{label} at {pct:.0f}% of daily budget — projected "
                           f"${proj_daily:.2f} vs ${limit:.2f} limit")
                    detail = json.dumps({"pct": pct, "projected": proj_daily, "budget": limit})
                    insert_insight(conn, acct_id, acct_id, "budget_warning", msg, detail)
                    generated += 1
    except Exception:
        pass

    # ── 15. REPEATED_READS_PROJECT (v3) ──
    # Surfaces the dominant waste pattern at project level. waste_events has
    # repeated_reads rows but insights.py had no rule reading them.
    try:
        rows = conn.execute(
            "SELECT project, account, "
            "       SUM(CASE WHEN detected_at > ? THEN 1 ELSE 0 END) AS last_7d, "
            "       COUNT(*) AS last_30d, "
            "       SUM(token_cost) AS cost_usd "
            "FROM waste_events "
            "WHERE pattern_type='repeated_reads' AND detected_at > ? "
            "GROUP BY project, account "
            "HAVING last_7d >= 3 OR last_30d >= 5",
            (_days_ago(7), _days_ago(30)),
        ).fetchall()
        for r in rows:
            proj = r["project"] or "Other"
            if _insight_exists_recent(conn, "repeated_reads_project", proj):
                continue
            n_7d = r["last_7d"] or 0
            n_30d = r["last_30d"] or 0
            cost = r["cost_usd"] or 0
            # cost is always 30-day. When the 7d trigger fired (n_7d>=3) we
            # surface the 7d count with 30d depth in parens. When only the
            # 30d trigger fired (n_7d<3, n_30d>=5) we describe the 30d window
            # alone — the previous unconditional "in 7d" wording produced
            # "re-read 0 times in 7d — $X wasted" on 30d-trigger rows.
            if n_7d >= 3:
                msg = (f"{proj} re-read the same files {n_7d} times in 7d "
                       f"({n_30d} in 30d) — ${cost:.2f} wasted. "
                       f"Add 'never re-read' rule to CLAUDE.md")
            else:
                msg = (f"{proj} re-read the same files {n_30d} times in 30d — "
                       f"${cost:.2f} wasted. Add 'never re-read' rule to CLAUDE.md")
            detail = json.dumps({"last_7d": n_7d, "last_30d": n_30d,
                                 "cost_usd": round(cost, 2)})
            insert_insight(conn, r["account"] or "all", proj,
                           "repeated_reads_project", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 16. MULTI_COMPACT_CHURN (v3) ──
    # Orthogonal to compaction_gap (didn't compact) and bad_compact_detected
    # (single compact lost context). This one fires when a session compacted
    # multiple times — context thrashing, split work into smaller tasks.
    try:
        rows = conn.execute(
            "WITH c AS ("
            "  SELECT session_id, project, COUNT(*) AS n_compacts, "
            "         MIN(timestamp) AS first_ts "
            "  FROM lifecycle_events WHERE event_type='compact' "
            "  GROUP BY session_id, project "
            "  HAVING n_compacts >= 2"
            ") "
            "SELECT project, COUNT(*) AS churn_sessions, "
            "       MAX(n_compacts) AS worst, "
            "       SUM(CASE WHEN first_ts > ? THEN 1 ELSE 0 END) AS last_7d "
            "FROM c GROUP BY project "
            "HAVING last_7d >= 2 OR churn_sessions >= 3",
            (_days_ago(7),),
        ).fetchall()
        for r in rows:
            proj = r["project"] or "Other"
            if _insight_exists_recent(conn, "multi_compact_churn", proj):
                continue
            worst = r["worst"] or 0
            sessions = r["churn_sessions"] or 0
            msg = (f"{proj} compacted {worst} times in a single session "
                   f"({sessions} churn sessions in 30d) — "
                   f"split work into smaller tasks instead of re-compacting")
            detail = json.dumps({"worst_compacts": worst,
                                 "churn_sessions": sessions,
                                 "last_7d": r["last_7d"]})
            acct_row = conn.execute(
                "SELECT account FROM sessions WHERE project=? LIMIT 1", (proj,)
            ).fetchone()
            acct = acct_row["account"] if acct_row else "all"
            insert_insight(conn, acct, proj, "multi_compact_churn", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 17. COST_OUTLIER_SESSION (v3) ──
    # Per-session surface for waste_events.pattern_type='cost_outlier'. The
    # data is populated by waste_patterns.py but no insight surfaced it.
    # DASH-032: surface the session's actual run date (MIN(sessions.timestamp))
    # instead of detected_at. detected_at clusters at scan time and confused
    # users into thinking "5 spikes today" when those sessions ran weeks ago.
    try:
        rows = conn.execute(
            "SELECT we.id AS we_id, we.session_id, we.project, we.account, "
            "       we.detected_at, we.token_cost, "
            "       MIN(s.timestamp) AS session_start_ts "
            "FROM waste_events we "
            "LEFT JOIN sessions s ON s.session_id = we.session_id "
            "WHERE we.pattern_type='cost_outlier' AND we.detected_at > ? "
            "GROUP BY we.id "
            "ORDER BY we.token_cost DESC",
            (_days_ago(7),),
        ).fetchall()
        for r in rows:
            proj = r["project"] or "Other"
            sid_short = (r["session_id"] or "")[:12]
            # Debounce per-session (not per-project) — key is sid_short
            if _insight_exists_recent(conn, "cost_outlier_session",
                                      f"{proj}_{sid_short}", hours=DEBOUNCE_WEEKLY_HOURS):
                continue
            cost = r["token_cost"] or 0
            session_start_ts = r["session_start_ts"]
            if session_start_ts:
                session_date_source = "session_join"
                session_date = datetime.fromtimestamp(
                    session_start_ts, tz=timezone.utc
                ).strftime("%Y-%m-%d")
            else:
                session_date_source = "fallback"
                session_date = datetime.fromtimestamp(
                    r["detected_at"], tz=timezone.utc
                ).strftime("%Y-%m-%d")
            flagged_date = datetime.fromtimestamp(
                r["detected_at"], tz=timezone.utc
            ).strftime("%Y-%m-%d")
            if session_date_source == "fallback" or session_date == flagged_date:
                msg = (f"{proj} spike — session {sid_short} on {session_date} "
                       f"cost ${cost:.2f}. Check for runaway loop or subagent chain")
            else:
                msg = (f"{proj} spike — session {sid_short} on {session_date} "
                       f"(flagged {flagged_date}) cost ${cost:.2f}. "
                       f"Check for runaway loop or subagent chain")
            detail = json.dumps({"session_id": r["session_id"],
                                 "cost_usd": round(cost, 2),
                                 "session_date": session_date,
                                 "flagged_date": flagged_date,
                                 "session_date_source": session_date_source})
            insert_insight(conn, r["account"] or "all",
                           f"{proj}_{sid_short}",
                           "cost_outlier_session", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 18. FIX_NEVER_MEASURED (v3) ──
    # Applied fix with zero fix_measurements after 24h — agentic-loop QA gap.
    # Fires BEFORE fix_regressing (which requires a verdict to exist).
    try:
        rows = conn.execute(
            "SELECT f.id, f.project, f.waste_pattern, f.created_at, "
            "       COUNT(m.id) AS meas_count "
            "FROM fixes f LEFT JOIN fix_measurements m ON f.id=m.fix_id "
            "WHERE f.status='applied' "
            "GROUP BY f.id "
            "HAVING meas_count = 0 "
            "  AND (strftime('%s','now') - f.created_at) > 24*3600"
        ).fetchall()
        for r in rows:
            proj = r["project"] or "Other"
            fid = r["id"]
            key = f"{proj}_fix{fid}"
            if _insight_exists_recent(conn, "fix_never_measured", key, hours=DEBOUNCE_DAILY_HOURS):
                continue
            hours = (_now() - (r["created_at"] or _now())) / 3600.0
            msg = (f"Fix #{fid} ({r['waste_pattern']}) applied {hours:.0f}h ago "
                   f"but never measured — run: cli.py measure {fid}")
            detail = json.dumps({"fix_id": fid, "hours_since_applied": round(hours, 1),
                                 "waste_pattern": r["waste_pattern"]})
            acct_row = conn.execute(
                "SELECT account FROM sessions WHERE project=? LIMIT 1", (proj,)
            ).fetchone()
            acct = acct_row["account"] if acct_row else "all"
            insert_insight(conn, acct, key, "fix_never_measured", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 19. SUBAGENT_MODEL_WASTE (v3.1) ──
    # Fires when a project's sub-agent work is dominantly mechanical
    # (optimize_possible verdict) with >$10 in mechanical cost. Actionable
    # remediation: CLAUDE_CODE_SUBAGENT_MODEL=claude-haiku-4-5.
    try:
        from analyzer import subagent_intelligence as _subagent_intel
        si = _subagent_intel(conn, "all")
        for proj, data in si.items():
            if data.get("verdict") != "optimize_possible":
                continue
            mech_cost = data.get("mechanical_cost") or 0
            if mech_cost <= 10.0:
                continue
            if _insight_exists_recent(conn, "subagent_model_waste", proj):
                continue
            savings = data.get("haiku_savings_estimate") or 0
            msg = (f"{proj}: ${mech_cost:.2f} in mechanical sub-agent work "
                   f"Haiku could handle. Set CLAUDE_CODE_SUBAGENT_MODEL="
                   f"claude-haiku-4-5 to save ~${savings:.2f}.")
            detail = json.dumps({
                "mechanical_cost": round(mech_cost, 2),
                "mechanical_count": data.get("mechanical_count") or 0,
                "total_subagent_cost": data.get("total_subagent_cost") or 0,
                "haiku_savings_estimate": round(savings, 2),
            })
            acct_row = conn.execute(
                "SELECT account FROM sessions WHERE project=? LIMIT 1", (proj,)
            ).fetchone()
            acct = acct_row["account"] if acct_row else "all"
            insert_insight(conn, acct, proj, "subagent_model_waste", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 21. UNBOUNDED_SUBAGENT_PROMPT (v3.2) ──
    # Fires for sub-agent sessions where:
    #   1. prompt_quality='unbounded' (cost amplifiers w/ no constraints)
    #   2. session cost > project sub-agent avg
    # Evidence: exact amplifier phrases and cost ratio stored in detail_json.
    # Debounce: per-session (168h) since the prompt is immutable.
    try:
        from scanner import extract_subagent_prompt, score_prompt_quality
        rows = conn.execute(
            # pq is the WORST verdict across the session's sub-agents, not the
            # alphabetical MAX. NULL was never the problem -- SQLite's MAX()
            # ignores NULLs. The real inversions: the literal 'unknown' sorts
            # above 'unbounded', so one prompt-less agent hid a genuinely
            # unbounded sibling; and 'scoped' sorts above 'balanced'. The
            # rule below keys on pq='unbounded', so it simply never fired for a
            # mixed session. The worst-ranked agent supplies source_path, via the
            # rank||path min-by trick, so the finding names the transcript it is
            # actually about rather than whichever path sorted highest.
            "WITH per_tx AS ("
            "  SELECT session_id, project, account, source_path, "
            "         SUM(cost_usd) AS cost, "
            "         MIN(CASE prompt_quality WHEN 'unbounded' THEN 1 "
            "                                 WHEN 'balanced'  THEN 2 "
            "                                 WHEN 'scoped'    THEN 3 "
            "                                 ELSE 4 END) AS pq_rank "
            "  FROM sessions WHERE is_subagent=1 AND timestamp > ? "
            "  GROUP BY session_id, source_path"
            "), sa_costs AS ("
            "  SELECT session_id, MAX(project) AS project, MAX(account) AS account, "
            "         SUM(cost) AS cost, "
            "         CASE MIN(pq_rank) WHEN 1 THEN 'unbounded' "
            "                           WHEN 2 THEN 'balanced' "
            "                           WHEN 3 THEN 'scoped' "
            "                           ELSE 'unknown' END AS pq, "
            "         substr(MIN(printf('%d|%s', pq_rank, source_path)), "
            "                instr(MIN(printf('%d|%s', pq_rank, source_path)), '|') + 1) "
            "           AS source_path "
            "  FROM per_tx GROUP BY session_id"
            "), project_avg AS ("
            "  SELECT project, AVG(cost) AS avg_cost FROM sa_costs GROUP BY project"
            ") "
            "SELECT s.session_id, s.project, s.account, s.cost, s.source_path, "
            "       p.avg_cost "
            "FROM sa_costs s JOIN project_avg p ON s.project = p.project "
            "WHERE s.pq='unbounded' AND s.cost > p.avg_cost "
            "ORDER BY s.cost DESC LIMIT 10",
            (_days_ago(30),),
        ).fetchall()
        for r in rows:
            sid = r["session_id"]
            sid_short = sid[:12]
            key = f"{r['project']}_{sid_short}"
            if _insight_exists_recent(conn, "unbounded_subagent_prompt",
                                      key, hours=DEBOUNCE_WEEKLY_HOURS):
                continue
            # Re-extract prompt for evidence — show actual phrases, not a claim
            prompt = extract_subagent_prompt(r["source_path"])
            quality = score_prompt_quality(prompt) if prompt else {}
            amps = quality.get("amplifiers_found", [])
            ratio = r["cost"] / (r["avg_cost"] or 1)
            msg = (f"{r['project']}: sub-agent {sid_short} used unbounded scope "
                   f"phrasing ({amps}) and cost ${r['cost']:.2f} "
                   f"({ratio:.1f}× project avg). If cost is surprising, "
                   f"consider adding a file list or stop condition.")
            detail = json.dumps({
                "session_id": sid,
                "cost_usd": round(r["cost"], 2),
                "ratio_vs_avg": round(ratio, 2),
                "amplifiers": amps,
                "constraints": quality.get("constraints_found", []),
            })
            insert_insight(conn, r["account"] or "all", key,
                           "unbounded_subagent_prompt", msg, detail)
            generated += 1
    except Exception:
        pass

    # ── 22. JIT_SKILL_WASTE (v3.3.1) ──
    # Fires when a project's sessions spend a high fraction of tool calls
    # on Read (proxy for upfront skill/doc loading). Skills loaded in the
    # first few turns but never re-referenced = ~6.9K tokens/session burned.
    # Calibrated from real data: read-heavy projects observed at ~20-30% read-ratio.
    # read_count + tool_call_count are denormalized per-session on every
    # turn row, so collapse to session granularity first via a CTE.
    try:
        rows = conn.execute(
            # Per TRANSCRIPT, not per session_id. Two reasons, both from the
            # shared-UUID format (a parent and its sub-agents share one
            # session_id, differing only by source_path):
            #   * MAX(tc) and MAX(rc) could come from DIFFERENT transcripts,
            #     making read_ratio a ratio of two unrelated agents.
            #   * MAX(is_subagent) is 1 for any parent that ever spawned one,
            #     so `WHERE sa = 0` silently dropped every such parent from the
            #     read-ratio population instead of just its children.
            "WITH sess AS ("
            "  SELECT session_id, source_path, project, account,"
            "         MAX(tool_call_count) AS tc, MAX(read_count) AS rc,"
            "         MAX(is_subagent) AS sa"
            "  FROM sessions GROUP BY session_id, source_path"
            ") "
            # The ratio averages over TRANSCRIPTS (above), but `sessions` must
            # stay in session units: the emitted message says "sessions average
            # N Read calls", est_tokens multiplies it by 6.9K, and
            # `HAVING sessions > 3` gates on it. COUNT(*) here would count
            # transcripts -- inflating the estimate, and counting the six
            # misclassified ssh-<uuid>/agent-*.jsonl files as sessions of their
            # own rather than folding them into their parent.
            "SELECT project, account, COUNT(DISTINCT session_id) AS sessions,"
            "       AVG(rc) AS avg_reads, AVG(tc) AS avg_tools,"
            "       AVG(CAST(rc AS FLOAT) / NULLIF(tc, 0)) AS read_ratio "
            "FROM sess "
            "WHERE sa = 0 AND tc > 5 AND rc > 0 "
            "GROUP BY project, account "
            "HAVING read_ratio > 0.20 AND avg_reads > 20 AND sessions > 3 "
            "ORDER BY read_ratio DESC LIMIT 5"
        ).fetchall()
        for r in rows:
            proj = r["project"]
            if _insight_exists_recent(conn, "jit_skill_waste", proj, hours=DEBOUNCE_DAILY_HOURS):
                continue
            ratio_pct = round((r["read_ratio"] or 0) * 100, 0)
            est_tokens = int(r["sessions"] * 6900)
            msg = (
                f"{proj}: sessions average {r['avg_reads']:.0f} Read calls "
                f"({ratio_pct:.0f}% of tool use). If skills load upfront, "
                f"each session burns ~6.9K tokens on unused context. "
                f"Move skills to /mnt/skills/ or trim CLAUDE.md to recover "
                f"~{est_tokens:,} tokens across {r['sessions']} sessions."
            )
            detail = json.dumps({
                "sessions": r["sessions"],
                "avg_reads_per_session": round(r["avg_reads"], 1),
                "avg_tool_calls_per_session": round(r["avg_tools"], 1),
                "read_ratio_pct": ratio_pct,
                "estimated_tokens_wasted": est_tokens,
                "fix": "Remove unused skills from CLAUDE.md; load JIT via /mnt/skills/",
            })
            insert_insight(conn, r["account"] or "all", proj,
                           "jit_skill_waste", msg, detail)
            generated += 1
    except Exception:
        pass

    # === BASELINE / SOS INSIGHTS (v4.5.0) ===
    # Baseline overhead rules consume from baseline_readings. They use
    # _insight_exists_recent() like the other rules above and never touch
    # session data directly.
    #
    # Cost model: ~$3.00 per 1M input-cache-write tokens (Sonnet mid-band,
    # matches overhead_audit.py). Monthly projection assumes ~30 sessions/mo
    # (one session per day) as a conservative floor. Upgrade when we
    # introduce a per-user session-rate signal.
    _BASELINE_PRICE_PER_TOKEN = 3.0 / 1_000_000
    _MONTHLY_SESSIONS = 30

    try:
        latest = get_latest_baseline(conn=conn)
        prev = get_previous_baseline(conn=conn)
        readings = get_baseline_readings(days=14, conn=conn)
    except Exception:
        latest, prev, readings = None, None, []

    # ── Rule: baseline_sos_spike ──
    # Fires when latest baseline > 20% higher than previous.
    if latest and prev and prev.get("total_tokens"):
        delta_tokens = latest["total_tokens"] - prev["total_tokens"]
        if delta_tokens > 0:
            delta_pct = (delta_tokens / prev["total_tokens"]) * 100.0
            if delta_pct >= 20.0:
                if not _insight_exists_recent(conn, "baseline_sos_spike", "baseline", hours=DEBOUNCE_DAILY_HOURS):
                    prev_names = {s.get("name") for s in prev.get("sources", [])}
                    new_sources = [s.get("name") for s in latest.get("sources", [])
                                   if s.get("name") not in prev_names]
                    delta_usd_monthly = delta_tokens * _BASELINE_PRICE_PER_TOKEN * _MONTHLY_SESSIONS
                    severity = "critical" if delta_pct > 40.0 else "warning"
                    msg = (
                        f"Baseline overhead jumped {delta_pct:.0f}% since last session "
                        f"(+{delta_tokens:,} tokens, ~${delta_usd_monthly:.2f}/mo)."
                    )
                    if new_sources:
                        msg += f" New sources: {', '.join(new_sources[:3])}"
                        if len(new_sources) > 3:
                            msg += f" (+{len(new_sources)-3} more)"
                    detail = json.dumps({
                        "delta_tokens": delta_tokens,
                        "delta_pct": round(delta_pct, 2),
                        "delta_usd_monthly": round(delta_usd_monthly, 2),
                        "new_sources": new_sources,
                        "severity": severity,
                    })
                    insert_insight(conn, "all", "baseline",
                                   "baseline_sos_spike", msg, detail)
                    generated += 1

    # ── Rule: baseline_dod_growing ──
    # Fires when 7-day baseline trend has positive slope (monotonic enough).
    if readings and len(readings) >= 3:
        # readings are newest-first; reverse for chronological slope
        chrono = list(reversed(readings[:7]))
        if len(chrono) >= 3:
            first = chrono[0]["total_tokens"] or 0
            last = chrono[-1]["total_tokens"] or 0
            if first > 0 and last > first:
                growth_pct = ((last - first) / first) * 100.0
                # Require at least 5% growth to fire (noise floor)
                if growth_pct >= 5.0:
                    if not _insight_exists_recent(conn, "baseline_dod_growing", "baseline", hours=DEBOUNCE_DAILY_HOURS):
                        msg = (
                            f"Baseline overhead has grown {growth_pct:.0f}% over the "
                            f"last {len(chrono)} days. Review recently added "
                            f"agents/skills/MCPs."
                        )
                        detail = json.dumps({
                            "total_growth_pct": round(growth_pct, 2),
                            "days": len(chrono),
                            "first_tokens": first,
                            "last_tokens": last,
                        })
                        insert_insight(conn, "all", "baseline",
                                       "baseline_dod_growing", msg, detail)
                        generated += 1

    # ── Rule: dead_overhead_source ──
    # A source has been in baseline for 7+ days but never appears in session project paths.
    if readings and len(readings) >= 7 and latest:
        # collect names that appeared in every one of the last 7 readings
        stable_names = None
        for r in readings[:7]:
            names = {s.get("name") for s in (r.get("sources") or []) if s.get("name")}
            stable_names = names if stable_names is None else (stable_names & names)
        stable_names = stable_names or set()
        # Names seen in project paths (session-level proxy). Subagent invocations
        # log agent names into session.project / waste_events.project too.
        try:
            known = {row[0] for row in conn.execute(
                "SELECT DISTINCT project FROM sessions WHERE project IS NOT NULL"
            ).fetchall()}
        except Exception:
            known = set()
        latest_by_name = {s.get("name"): s for s in latest.get("sources", [])}
        for name in sorted(stable_names):
            if not name or name in known:
                continue
            src = latest_by_name.get(name)
            if not src:
                continue
            # Only fire for agents / skills / mcps (claudemd is always used)
            if src.get("type") == "claudemd":
                continue
            # Keyword match: any session.project name contains this source name?
            if any(name and name in (k or "") for k in known):
                continue
            if _insight_exists_recent(conn, "dead_overhead_source", name, hours=DEBOUNCE_STRUCTURAL_HOURS):
                continue
            tokens = int(src.get("tokens") or 0)
            usd_monthly = tokens * _BASELINE_PRICE_PER_TOKEN * _MONTHLY_SESSIONS
            msg = (
                f"'{name}' ({src.get('type')}) has been in your context overhead for "
                f"7+ days but appears unused. Removing it saves ~{tokens:,} tokens/session "
                f"(~${usd_monthly:.2f}/mo)."
            )
            detail = json.dumps({
                "name": name,
                "type": src.get("type"),
                "tokens": tokens,
                "usd_monthly": round(usd_monthly, 2),
                "suggested_action": "disable",
                "path": src.get("path"),
            })
            insert_insight(conn, "all", name,
                           "dead_overhead_source", msg, detail)
            generated += 1

    # ── Rule: claudemd_bloat ──
    # Any CLAUDE.md source exceeds 2000 tokens.
    if latest:
        total_baseline = max(int(latest.get("total_tokens") or 0), 1)
        for src in latest.get("sources", []):
            if src.get("type") != "claudemd":
                continue
            tokens = int(src.get("tokens") or 0)
            if tokens < 2000:
                continue
            key = src.get("path") or src.get("name") or "claudemd"
            if _insight_exists_recent(conn, "claudemd_bloat", key, hours=DEBOUNCE_STRUCTURAL_HOURS):
                continue
            pct = (tokens / total_baseline) * 100.0
            msg = (
                f"CLAUDE.md at {key} is {tokens:,} tokens "
                f"({pct:.0f}% of your baseline overhead). "
                f"Consider splitting into project-specific files."
            )
            detail = json.dumps({
                "path": src.get("path"),
                "tokens": tokens,
                "pct_of_baseline": round(pct, 2),
                "threshold": 2000,
            })
            insert_insight(conn, "all", key,
                           "claudemd_bloat", msg, detail)
            generated += 1

    conn.commit()
    if should_close:
        conn.close()

    return generated

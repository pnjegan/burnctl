"""burnctl fix-rules — generate a CLAUDE.md rules section from YOUR waste.

Reads waste_events + compliance_events from the local DB and emits a
paste-ready CLAUDE.md section. Only patterns that appear in the DB get
rules — no generic advice, no hallucinated templates.

Sibling to fix_generator.py (agentic, per-event, LLM-backed). This
module is deterministic, aggregate, offline.

Entry point:
    generate_claude_md_rules(db_path=None) -> str

Monthly-saving estimate is (SUM(token_cost) / days_in_window) * 30.
When the data window is <7 days the output tags the number
"(thin data)" so operators don't over-trust it.
"""

import os
import sqlite3

from db import connect_existing
from datetime import datetime


# ─── DB location (matches overhead_audit.load_db) ────────────────

def load_db(db_path=None):
    """Open the one burnctl DB, or None. An explicit db_path wins (callers
    that already resolved one); otherwise resolution is db.resolved_db_path()
    -- the single order. See the note in overhead_audit.load_db().
    """
    if db_path:
        return connect_existing(db_path) if os.path.exists(db_path) else None
    from db import resolved_db_path
    p = resolved_db_path()
    return connect_existing(p) if p else None


# ─── Pattern → rule templates ────────────────────────────────────
# Key = waste_events.pattern_type (or compliance_events.pattern_id for
# compliance). Only patterns present in the DB emit a section.

WASTE_TEMPLATES = {
    "floundering": {
        "heading": "Stop retry loops",
        "lines": [
            "- If a bash command fails 3 times consecutively, STOP.",
            "  Report the error. Do not retry. Ask for guidance.",
            "- Never retry the same approach more than 3 times.",
        ],
    },
    "repeated_reads": {
        "heading": "Prevent repeated file reads",
        "lines": [
            "- Before reading any file, check if it was already read",
            "  this session. If yes, use the cached content.",
            "- Never read the same file twice in one session.",
            "- Use Read tool results from earlier in context —",
            '  do not re-read to "refresh".',
        ],
    },
    "deep_no_compact": {
        "heading": "Context compaction rules",
        "lines": [
            "- When context reaches 60%, run /compact immediately.",
            "- Never let context exceed 80% without compacting.",
            "- After compaction, confirm key facts are retained",
            "  before continuing.",
        ],
    },
    "rerun_after_compaction": {
        "heading": "Don't pay twice for subagent work",
        "lines": [
            "- NOTE the dollar figure for this pattern is an ESTIMATE. A spawn",
            "  cannot be linked to its subagent transcript, so the cost is",
            "  attributed by time, and a repeat may be deliberate rather than",
            "  wasted. Treat it as a candidate to investigate, not a bill.",
            "- Before spawning a subagent, check whether an earlier subagent",
            "  in this session already answered the same question. If the",
            "  context was compacted, the answer may be gone from view but",
            "  was already paid for.",
            "- Write a subagent's result into a file or a message as soon as",
            "  it returns. A result that only exists in context is lost at the",
            "  next auto-compaction, and the only way to get it back is to buy",
            "  it again.",
            "- Never re-issue an identical Task/Agent prompt to 'refresh' a",
            "  result. Re-read the artifact it produced instead.",
        ],
    },
    "cost_outlier": {
        "heading": "Session cost guardrails",
        "lines": [
            "- If a single session exceeds 3x your project's average cost,",
            "  stop and summarise progress. Start a fresh session.",
            "- Break tasks >2h estimated work into separate sessions.",
        ],
    },
    "oververbose_tool": {
        "heading": "Output terseness",
        "lines": [
            "- Keep all responses under 200 words unless explicitly asked",
            "  for detail.",
            "- Use bullet points for lists. No preamble. No summaries",
            "  of what you just did.",
            "- Code only: no explanation unless asked.",
        ],
    },
}

COMPLIANCE_TEMPLATES = {
    "four_tier_compaction": {
        "heading": "Four-tier compaction compliance",
        "lines": [
            "- Always follow the four-tier compaction hierarchy:",
            "  1. In-context summary first",
            "  2. /compact if >60% context",
            "  3. Handoff doc if switching tasks",
            "  4. Fresh session if context is polluted",
        ],
    },
}

# v4.3.0: browser-specific patterns from claude_ai_snapshots.
# These are claude.ai browser usage, distinct from Claude Code JSONL.
BROWSER_TEMPLATES = {
    "long_session": {
        "heading": "Stop long browser sessions",
        "context": "This is a claude.ai browser pattern, not Claude Code.",
        "lines": [
            "Long sessions cost 3-5x more per answer because every",
            "message re-reads the entire conversation history.",
            "",
            "Rule: Start a new claude.ai conversation when:",
            "- You switch to a different task",
            "- A session reaches 30 minutes",
            "- You've pasted more than 3 large outputs",
        ],
    },
    "fragmented_topic": {
        "heading": "Avoid fragmented topic sessions",
        "context": "This is a claude.ai browser pattern, not Claude Code.",
        "lines": [
            "Multiple short sessions on the same topic cost more",
            "than one focused session — each new chat loses context",
            "and rebuilds it from scratch.",
            "",
            "Rule: For ongoing work, continue in the same conversation.",
            "Only start fresh when genuinely switching topics.",
        ],
    },
    "consecutive_peak": {
        "heading": "Reset context between back-to-back sessions",
        "context": "This is a claude.ai browser pattern, not Claude Code.",
        "lines": [
            "Sessions starting <10 min after another often carry",
            "residual context from the previous task — re-reads and",
            "partial re-summarisation bill at full input rate.",
            "",
            "Rule: When you start a new task within 10 min of ending",
            "another, open a fresh conversation — don't re-use the",
            "previous tab.",
        ],
    },
}


# ─── Aggregates ──────────────────────────────────────────────────

def _waste_aggregates(conn, window_days=30):
    """Return {pattern_type: {"occurrences": n, "cost": $, "days": d}}.

    NOTE: `days` is fixed to the actual audit window (default 30d),
    NOT the calendar spread between first/last occurrence. The old
    spread-based calc let tightly-clustered events (e.g. floundering/
    retry loops firing minutes apart in one session) collapse toward
    days=1, causing _monthly_estimate to multiply that cluster's cost
    by up to ~30x. Fixed 2026-07-17 -- see RECONCILE.md / backup
    fix_rules.py.bak-* for the prior version.
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT pattern_type,
               COUNT(*),
               COALESCE(SUM(token_cost), 0)
        FROM waste_events
        WHERE detected_at >= strftime('%s','now') - (? * 86400)
        GROUP BY pattern_type
        HAVING COUNT(*) > 0
    """, (window_days,))
    out = {}
    for pt, n, cost in cur.fetchall():
        out[pt] = {
            "occurrences": int(n),
            "cost": float(cost or 0),
            "days": window_days,
        }
    return out


def _compliance_aggregates(conn):
    """Return {pattern_id: {"violations": n}} for status='violated'.

    ``compliance_events`` is a legacy table with no current writer; ``init_db``
    does not create it, so a fresh install has no such table. Treat its absence
    as "no compliance data" (empty) rather than crashing — a missing table is a
    no-data case, not a failure.
    """
    import sqlite3
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT pattern_id, COUNT(*)
            FROM compliance_events
            WHERE status = 'violated'
            GROUP BY pattern_id
            HAVING COUNT(*) > 0
        """)
    except sqlite3.OperationalError as e:
        if "no such table" in str(e).lower():
            return {}
        raise
    return {pid: {"violations": int(n)} for pid, n in cur.fetchall()}


def _browser_aggregates(db_path=None):
    """Return {pattern_type: {"count": n, "cost": $}} for browser patterns.

    Browser patterns come from claude_ai_snapshots via the in-memory
    browser_sessions.get_waste_patterns() helper — no DB writes.
    """
    try:
        from browser_sessions import get_waste_patterns
    except ImportError:
        return {}
    try:
        patterns = get_waste_patterns(db_path=db_path)
    except Exception:
        return {}

    out = {}
    for p in patterns:
        pt = p.get("pattern_type")
        if not pt:
            continue
        row = out.setdefault(pt, {"count": 0, "cost": 0.0})
        row["count"] += 1
        row["cost"] += float(p.get("cost_est_usd") or 0)
    return out


def _monthly_estimate(cost, days):
    """(cost over window) / days * 30. Clamp small windows."""
    if cost <= 0 or days <= 0:
        return 0.0
    return (cost / days) * 30.0


# ─── Renderer ────────────────────────────────────────────────────

def _fmt_usd(n):
    if n >= 1000:
        return f"${n:,.0f}"
    if n >= 10:
        return f"${n:,.0f}"
    return f"${n:.2f}"


def generate_claude_md_rules(db_path=None):
    conn = load_db(db_path)
    if not conn:
        return (
            "burnctl fix-rules — no database found.\n"
            "Run `burnctl scan` first, then re-run this command.\n"
        )

    waste = _waste_aggregates(conn)
    compliance = _compliance_aggregates(conn)
    conn.close()

    # v4.3.0 browser patterns (read from claude_ai_snapshots via in-memory
    # detector — separate data source, no DB writes, safe to fail silently).
    browser = _browser_aggregates(db_path)

    if not waste and not compliance and not browser:
        return (
            "burnctl fix-rules — no waste_events, compliance violations, or\n"
            "browser session patterns in DB.\n"
            "Either your usage is already clean, or scan hasn't run yet.\n"
        )

    today = datetime.utcnow().strftime("%Y-%m-%d")
    bar = "=" * 61

    lines = []
    lines.append(bar)
    lines.append(f"burnctl fix-rules — {today}")
    lines.append("Generated from YOUR real waste data (not generic advice)")
    if browser:
        lines.append("Includes browser session patterns from claude_ai_snapshots")
    lines.append(bar)
    lines.append("")

    # Compute sections in descending cost order (waste), then compliance.
    waste_rows = []
    total_monthly = 0.0
    for pt, stats in waste.items():
        if pt not in WASTE_TEMPLATES:
            continue  # skip unknown pattern_types — never fabricate a rule
        monthly = _monthly_estimate(stats["cost"], stats["days"])
        total_monthly += monthly
        waste_rows.append((pt, stats, monthly))
    waste_rows.sort(key=lambda r: r[2], reverse=True)

    # Truth-first: only show a headline total if every pattern has ≥7 days
    # of data backing it. Otherwise the extrapolation isn't defensible.
    any_thin = any(stats["days"] < 7 for _, stats, _ in waste_rows)

    lines.append("Paste this section into your CLAUDE.md:")
    lines.append("")
    lines.append("## Token Efficiency Rules (auto-generated by burnctl)")
    if any_thin or not waste_rows:
        lines.append(
            "## Based on your top waste patterns "
            "(headline estimate unavailable — <7 days of data)"
        )
    else:
        lines.append(
            f"## Based on your top waste patterns — estimated "
            f"{_fmt_usd(total_monthly)}/mo savings"
        )
    lines.append("")

    thin_data_flag = False
    for pt, stats, monthly in waste_rows:
        tmpl = WASTE_TEMPLATES[pt]
        thin = stats["days"] < 7
        if thin:
            thin_data_flag = True
        tag = " (thin data)" if thin else ""
        lines.append(
            f"### {tmpl['heading']} ({pt} — {stats['occurrences']} events, "
            f"{_fmt_usd(monthly)}/mo{tag})"
        )
        lines.extend(tmpl["lines"])
        lines.append("")

    for pid, stats in compliance.items():
        if pid not in COMPLIANCE_TEMPLATES:
            continue  # never fabricate compliance rules
        tmpl = COMPLIANCE_TEMPLATES[pid]
        lines.append(
            f"### {tmpl['heading']} ({pid} — {stats['violations']} violations)"
        )
        lines.extend(tmpl["lines"])
        lines.append("")

    # Browser session patterns (v4.3.0). Sorted by detected cost, descending.
    # Cost labelled "detected" — not monthly — because browser data window
    # is <7 days on first runs and we don't extrapolate thin data.
    for pt, stats in sorted(browser.items(), key=lambda kv: kv[1]["cost"], reverse=True):
        if pt not in BROWSER_TEMPLATES:
            continue
        tmpl = BROWSER_TEMPLATES[pt]
        cost_tag = f", ~{_fmt_usd(stats['cost'])} detected (est.)" if stats["cost"] > 0 else ""
        lines.append(
            f"### {tmpl['heading']} ({pt} — {stats['count']} detected{cost_tag})"
        )
        lines.append(tmpl["context"])
        lines.append("")
        lines.extend(tmpl["lines"])
        lines.append("")

    lines.append(bar)
    lines.append("These rules target YOUR specific waste patterns.")
    if thin_data_flag:
        lines.append(
            "Note: some estimates are from <7 days of data — treat as"
        )
        lines.append("directional, not precise. Re-run after more scans.")
    lines.append("Run `burnctl measure` after 7 days to verify savings.")
    lines.append(bar)
    lines.append("")

    return "\n".join(lines)


# ─── CLI shim ────────────────────────────────────────────────────

def main():
    print(generate_claude_md_rules())


if __name__ == "__main__":
    main()

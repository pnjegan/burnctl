"""Fix Tracker — record a fix, measure whether it worked.

Workflow:
  1. User records a fix for a project + waste pattern via `POST /api/fixes`
     or `cli.py fix add`. burnctl snapshots the project's current metrics
     into `fixes.baseline_json`.
  2. User applies the fix to their CLAUDE.md / settings.json / prompts /
     architecture and uses Claude Code normally for a week.
  3. User runs `POST /api/fixes/{id}/measure` (or `cli.py measure {id}`).
     burnctl captures a fresh snapshot, diffs it against the baseline,
     assigns a plan-aware verdict, and stores the measurement.
  4. The dashboard shows the before/after delta; a share-card endpoint
     produces a plain-text receipt the user can paste anywhere.

Reporting framing — the module's most important contract:

  Reported metrics are pattern-scoped observations over a project
  window, shown alongside the list of fixes applied during that
  window. The module never claims "fix X saved $Y" — baselines are
  project-scoped, so causal attribution to a single fix isn't
  supportable. The relationship between fixes and outcomes is
  correlation, not causation.

  * Max / Pro (flat subscription):
      Numbers are counts and ratios (pattern events before/after,
      window efficiency). No dollar claim — plan cost is fixed.
  * API (pay-per-token):
      Dollars are real and per-request attributable. Cost-based
      deltas are honest here in a way they can't be on flat plans.

The verdict logic, delta JSON, share card, and CLI output all branch
on `plan_type` to keep those two worlds from being conflated.
"""

import json
import os
import re
import sqlite3
import time
from collections import defaultdict

from db import (
    get_conn, get_accounts_config, insert_fix, get_fix, get_all_fixes,
    update_fix_status, insert_fix_measurement, get_fix_measurements,
    get_latest_fix_measurement,
)


# ─── Constants ───────────────────────────────────────────────────

WASTE_PATTERNS = [
    "floundering",
    "repeated_reads",
    "deep_no_compact",
    "cost_outlier",
    "cache_spike",
    "model_waste",
    "compaction_late",
    "custom",
]

FIX_TYPES = [
    "claude_md",
    "settings_json",
    "prompt",
    "architecture",
    "other",
]

WASTE_PATTERN_LABELS = {
    "floundering":       "Floundering (tool retry loops)",
    "repeated_reads":    "Repeated file reads",
    "deep_no_compact":   "Deep session without compaction",
    "cost_outlier":      "Cost outlier session",
    "cache_spike":       "Cache creation spike",
    "model_waste":       "Model waste (Opus for small outputs)",
    "compaction_late":   "Compaction fired too late",
    "custom":            "Custom pattern",
}

# Plan-aware thresholds. Applied to the delta computation in
# `determine_verdict` — see the body of that function for how they're used.
MIN_SESSIONS_FOR_VERDICT = 3
WASTE_IMPROVING_PCT = 20
WASTE_WORSENED_PCT = 10
WINDOW_IMPROVING_PCT = 15
WINDOW_WORSENED_PCT = 10
COST_IMPROVING_PCT = 10
COST_WORSENED_PCT = 10
CONFIRM_MIN_DAYS = 7


# ─── Unknown cost ────────────────────────────────────────────────

CANNOT_COMPARE = "cannot_compare"


class _UnknownCost:
    """Prints as "unknown" wherever a caller formats a cost as a number.

    Stored deltas hold None (JSON null). `burnctl measure` formats the delta it
    gets back with specs like `<10.2f`, which None cannot survive, and a number
    would have to be a made-up one. Not a float on purpose: json.dumps would
    write a float subclass as its value, i.e. 0.0.
    """

    def __format__(self, spec):
        width = re.match(r"[<>^]?\d+", spec)
        return format("unknown", width.group() if width else "")

    def __str__(self):
        return "unknown"

    def __bool__(self):
        return False

    def __lt__(self, other):
        return False

    __gt__ = __le__ = __ge__ = __lt__


UNKNOWN_COST = _UnknownCost()


def _printable(delta):
    """`delta` with its unknown costs formattable. For display, not storage."""
    out = dict(delta)
    for key in ("cost_usd", "avg_cost_per_session"):
        out[key] = {k: UNKNOWN_COST if v is None else v
                    for k, v in delta[key].items()}
    if out["api_equivalent_savings_monthly"] is None:
        out["api_equivalent_savings_monthly"] = UNKNOWN_COST
    return out


def _unpriced_rows(conn, snapshot, project, since):
    """How many requests behind `snapshot` have no known cost.

    Snapshots stored before this count existed do not carry it, and their
    cost_usd silently left those requests out. Their rows are still in the
    database, so count them over the window the snapshot covered.
    """
    if "unpriced_rows" in snapshot:
        return snapshot["unpriced_rows"]
    until = snapshot.get("captured_at")
    if not until:
        return 0
    return conn.execute(
        "SELECT COUNT(*) FROM sessions WHERE project = ? AND cost_usd IS NULL "
        "AND timestamp >= ? AND timestamp <= ?", (project, since, until),
    ).fetchone()[0]


def _unpriced_counts(conn, fix, baseline, current):
    """(before, after) requests of unknown cost, for one fix's comparison."""
    window = max(baseline.get("days_window", 7), 1) * 86400
    return (
        _unpriced_rows(conn, baseline, fix["project"],
                       (baseline.get("captured_at") or 0) - window),
        _unpriced_rows(conn, current, fix["project"], fix["created_at"] or 0),
    )


def _recheck_stored(conn, fix, baseline, measurement):
    """Withdraw a stored result that compared an unknown cost. In memory only.

    Measurements stored before `unpriced_rows` existed may hold a saving that
    was really missing spend. They are not re-measured on their own: a
    confirmed fix is skipped by every automatic path. Returns True if withdrawn.
    """
    delta = measurement["delta"]
    if "unpriced_rows" in delta:
        return False
    before, after = _unpriced_counts(conn, fix, baseline,
                                     measurement["metrics"])
    if not (before or after):
        return False
    delta["unpriced_rows"] = {"before": before, "after": after}
    for key in ("cost_usd", "avg_cost_per_session"):
        old = delta.get(key) or {}
        delta[key] = {"before": None if before else old.get("before"),
                      "after": None if after else old.get("after"),
                      "pct_change": None}
    delta["api_equivalent_savings_monthly"] = None
    measurement["verdict"] = CANNOT_COMPARE
    return True


# ─── Plan lookup ─────────────────────────────────────────────────

def get_project_plan_info(conn, project):
    """Return (account_id, plan_type, monthly_cost_usd) for a project.

    We look up the first session row for the project to find its account,
    then read plan + monthly cost from the accounts table. Returns
    ('all', 'max', 0.0) if the project has no data yet (new install path).
    """
    row = conn.execute(
        "SELECT account FROM sessions WHERE project = ? LIMIT 1",
        (project,),
    ).fetchone()
    acct_id = (row["account"] if row else None) or "all"
    accounts = get_accounts_config(conn)
    info = accounts.get(acct_id) or {}
    plan = info.get("plan") or "max"
    cost = float(info.get("monthly_cost_usd") or 0)
    return acct_id, plan, cost


# ─── Baseline capture ────────────────────────────────────────────

def capture_baseline(conn, project, days_window=7, since_override=None):
    """Snapshot the project's key metrics. Safe to call repeatedly — the
    snapshot is self-contained and travels inside `fixes.baseline_json`.

    `since_override`: when provided (unix ts), overrides the default
    "last N days" window. Used at measure time to scope the current
    snapshot to sessions AFTER the fix was applied — without it, every
    fix for the same project gets an identical current snapshot."""
    acct_id, plan, plan_cost = get_project_plan_info(conn, project)
    if since_override is not None:
        since = int(since_override)
    else:
        since = int(time.time()) - (days_window * 86400)

    # Aggregate session rows for this project in the window
    agg = conn.execute(
        """SELECT
             COUNT(DISTINCT session_id) AS sessions,
             COALESCE(SUM(cost_usd), 0) AS total_cost,
             COALESCE(SUM(cache_read_tokens), 0) AS cache_read,
             COALESCE(SUM(cache_creation_tokens), 0) AS cache_create,
             COALESCE(SUM(input_tokens), 0) AS input_tok,
             COALESCE(SUM(output_tokens), 0) AS output_tok,
             COUNT(*) AS total_rows,
             COALESCE(SUM(cost_usd IS NULL), 0) AS unpriced_rows,
             COALESCE(SUM(CASE WHEN compaction_detected=1 THEN 1 ELSE 0 END), 0) AS compactions,
             COALESCE(SUM(CASE WHEN is_subagent=1 THEN cost_usd ELSE 0 END), 0) AS subagent_cost
           FROM sessions
           WHERE project = ? AND timestamp >= ?""",
        (project, since),
    ).fetchone()

    sessions_count = agg["sessions"] or 0
    total_cost = float(agg["total_cost"] or 0)
    cache_read = int(agg["cache_read"] or 0)
    cache_create = int(agg["cache_create"] or 0)
    input_tok = int(agg["input_tok"] or 0)
    output_tok = int(agg["output_tok"] or 0)
    total_rows = int(agg["total_rows"] or 0)
    compactions = int(agg["compactions"] or 0)
    subagent_cost = float(agg["subagent_cost"] or 0)

    avg_cost_per_session = (total_cost / sessions_count) if sessions_count > 0 else 0.0

    total_cache_activity = cache_read + cache_create
    cache_hit_rate = (cache_read / total_cache_activity * 100) if total_cache_activity > 0 else 0.0

    total_tokens = input_tok + cache_read  # inbound context size
    avg_tokens_per_turn = (total_tokens / total_rows) if total_rows > 0 else 0.0
    avg_cache_read_per_turn = (cache_read / total_rows) if total_rows > 0 else 0.0

    avg_turns_per_session = (total_rows / sessions_count) if sessions_count > 0 else 0.0
    compaction_rate = (compactions / sessions_count) if sessions_count > 0 else 0.0

    # Waste events within the same window
    waste_rows = conn.execute(
        """SELECT pattern_type, COUNT(*) AS n
           FROM waste_events
           WHERE project = ? AND detected_at >= ?
           GROUP BY pattern_type""",
        (project, since),
    ).fetchall()
    waste = {
        "floundering": 0,
        "repeated_reads": 0,
        "deep_no_compact": 0,
        "cost_outliers": 0,
        "rerun_after_compaction": 0,
        "total": 0,
    }
    for r in waste_rows:
        pt = r["pattern_type"]
        n = r["n"] or 0
        if pt == "floundering":
            waste["floundering"] = n
        elif pt == "repeated_reads":
            waste["repeated_reads"] = n
        elif pt == "deep_no_compact":
            waste["deep_no_compact"] = n
        elif pt == "cost_outlier":
            waste["cost_outliers"] = n
        elif pt == "rerun_after_compaction":
            waste["rerun_after_compaction"] = n
        waste["total"] += n

    # Token waste attribution — conservative per-turn scaling.
    #
    # Each floundering event represents ~1 wasted turn (Claude retried the
    # same tool without progress). Each repeated_read event represents
    # ~2 extra `Read` calls beyond the first necessary one. Both are scaled
    # by per-turn token averages, NOT per-session. Scaling by per-session
    # values wildly over-counts under prompt caching (cache_read dwarfs
    # everything else) and makes waste_free_ratio collapse to 0.
    REPEATED_READ_EXTRA_TURNS = 2
    tokens_wasted_on_floundering = int(waste["floundering"] * avg_tokens_per_turn)
    tokens_wasted_on_repeated_reads = int(
        waste["repeated_reads"] * REPEATED_READ_EXTRA_TURNS * avg_cache_read_per_turn
    )
    wasted_total = tokens_wasted_on_floundering + tokens_wasted_on_repeated_reads

    if total_tokens > 0:
        waste_free_ratio = max(0.0, (total_tokens - wasted_total) / total_tokens * 100)
    else:
        waste_free_ratio = 0.0

    # Sub-agent cost share
    subagent_cost_pct = (subagent_cost / total_cost * 100) if total_cost > 0 else 0.0

    # Window burn → files_per_window
    # We use window_burns if populated for this account, otherwise derive
    # sessions-per-5-hour-block from session timestamps.
    fpw = _estimate_files_per_window(conn, project, acct_id, since)

    # Window hit rate (0..1) — fraction of rolled-up windows that hit 100%
    hit = conn.execute(
        "SELECT COALESCE(AVG(CASE WHEN hit_limit=1 THEN 1.0 ELSE 0.0 END), 0) "
        "FROM window_burns WHERE account = ?",
        (acct_id,),
    ).fetchone()
    window_hit_rate = float((hit[0] or 0)) if hit else 0.0

    baseline = {
        "project": project,
        "captured_at": int(time.time()),
        "days_window": days_window,
        "plan_type": plan,
        "plan_cost_usd": plan_cost,
        "sessions_count": sessions_count,
        # Costs here cover priced requests only; unpriced_rows is how many
        # were left out. Never compare costs without checking it.
        "unpriced_rows": int(agg["unpriced_rows"]),
        "cost_usd": round(total_cost, 4),
        "avg_cost_per_session": round(avg_cost_per_session, 4),
        "cache_hit_rate": round(cache_hit_rate, 2),
        "avg_turns_per_session": round(avg_turns_per_session, 1),
        "compaction_events": compactions,
        "compaction_rate": round(compaction_rate, 2),
        "waste_events": waste,
        "subagent_cost_pct": round(subagent_cost_pct, 1),
        "window_hit_rate": round(window_hit_rate, 3),
        "tokens_wasted_on_floundering": tokens_wasted_on_floundering,
        "tokens_wasted_on_repeated_reads": tokens_wasted_on_repeated_reads,
        "waste_free_ratio": round(waste_free_ratio, 2),
        "files_per_window": fpw,
        # Scratch fields used by compute_delta
        "_total_tokens": total_tokens,
        "_avg_tokens_per_turn": round(avg_tokens_per_turn, 2),
        "_avg_cache_read_per_turn": round(avg_cache_read_per_turn, 2),
    }
    return baseline


def _estimate_files_per_window(conn, project, acct_id, since):
    """Approximate 'sessions completed per 5-hour window' for this project.

    Implementation: count distinct session_ids, bucket their first-seen
    timestamps into 5-hour buckets, then average. Returns an integer.
    """
    rows = conn.execute(
        """SELECT session_id, MIN(timestamp) AS first_seen
           FROM sessions
           WHERE project = ? AND timestamp >= ?
           GROUP BY session_id""",
        (project, since),
    ).fetchall()
    if not rows:
        return 0
    buckets = defaultdict(int)
    for r in rows:
        ts = r["first_seen"] or 0
        buckets[ts // 18000] += 1
    if not buckets:
        return 0
    return int(round(sum(buckets.values()) / len(buckets)))


# ─── Delta computation + verdict ─────────────────────────────────

_PCT_CHANGE_MIN = -100.0
_PCT_CHANGE_MAX = 500.0


def _pct_change(before, after):
    """Signed percent change, clamped to [-100%, +500%].

    Returns 0 when `before` is 0 (avoids inf). Values outside the clamp
    range are capped at the boundary — a 9900% metric move (e.g. 1 → 100
    waste events) would distort the verdict if surfaced raw. Callers that
    need to know the value was clamped can use `is_anomalous_pct_change()`.

    The clamp is defensive: tiny baselines (n=1 waste events, n=1 session)
    produce misleading percentages that get passed into display and (in
    older code paths) into dollar math. Real improvements that happen to
    exceed +500% are genuinely extreme and should be treated as anomalies
    rather than headlined.
    """
    if before == 0:
        return 0.0
    raw = ((after - before) / before) * 100.0
    clamped = max(_PCT_CHANGE_MIN, min(_PCT_CHANGE_MAX, raw))
    return round(clamped, 1)


def is_anomalous_pct_change(before, after):
    """True if the raw pct-change would exceed the [-100, +500] clamp.

    Use from verdict / display code to add an 'anomalous' note next to
    numbers that hit the cap — e.g. waste_events moved from 1 to 20
    (raw +1900%, clamped to +500%)."""
    if before == 0:
        return False
    raw = ((after - before) / before) * 100.0
    return raw < _PCT_CHANGE_MIN or raw > _PCT_CHANGE_MAX


def compute_delta(conn, fix_id, current=None):
    """Capture current metrics for the fixed project, diff against baseline,
    assign a verdict, return (delta_json, verdict, current_metrics).

    When `current` is None (default), capture a fresh snapshot live. When a
    dict is passed (same shape as capture_baseline's return), use it as-is
    — point-in-time rendering for callers that need render stability."""
    fix = get_fix(conn, fix_id)
    if not fix:
        return None, "not_found", None
    baseline = json.loads(fix["baseline_json"] or "{}")
    project = fix["project"]
    plan_type = baseline.get("plan_type", "max")
    plan_cost = baseline.get("plan_cost_usd", 0)

    # BUG 1 fix: current snapshot must be scoped to sessions AFTER the fix
    # was recorded, not "last 7 days" of the project — otherwise every fix
    # for the same project returns identical numbers.
    if current is None:
        current = capture_baseline(
            conn, project,
            days_window=baseline.get("days_window", 7),
            since_override=fix["created_at"] or 0,
        )

    # Sessions since the fix was recorded (ANY row belonging to a session_id
    # with a timestamp after fix.created_at)
    sessions_since = conn.execute(
        """SELECT COUNT(DISTINCT session_id) FROM sessions
           WHERE project = ? AND timestamp > ?""",
        (project, fix["created_at"] or 0),
    ).fetchone()[0] or 0

    now = int(time.time())
    days_elapsed = max(int((now - (fix["created_at"] or now)) / 86400), 0)

    before_waste = baseline.get("waste_events", {}) or {}
    after_waste = current.get("waste_events", {}) or {}

    def _waste_delta(key):
        b = before_waste.get(key, 0) or 0
        a = after_waste.get(key, 0) or 0
        return {"before": b, "after": a, "pct_change": _pct_change(b, a)}

    total_before = before_waste.get("total", 0) or 0
    total_after = after_waste.get("total", 0) or 0

    # Backward-compat read: waste_free_ratio is the current key name;
    # historical baseline_json rows still carry effective_window_pct.
    before_eff = (baseline.get("waste_free_ratio")
                  or baseline.get("effective_window_pct") or 0)
    after_eff = (current.get("waste_free_ratio")
                 or current.get("effective_window_pct") or 0)

    before_fpw = baseline.get("files_per_window", 0) or 0
    after_fpw = current.get("files_per_window", 0) or 0

    before_cps = baseline.get("avg_cost_per_session", 0) or 0
    after_cps = current.get("avg_cost_per_session", 0) or 0

    before_total_cost = baseline.get("cost_usd", 0) or 0
    after_total_cost = current.get("cost_usd", 0) or 0

    # Token savings are the reduction in attributed waste tokens
    tokens_saved = max(
        (baseline.get("tokens_wasted_on_floundering", 0)
         + baseline.get("tokens_wasted_on_repeated_reads", 0))
        - (current.get("tokens_wasted_on_floundering", 0)
           + current.get("tokens_wasted_on_repeated_reads", 0)),
        0,
    )

    # API-equivalent monthly savings — per-session efficiency × expected
    # monthly session volume. The old "total_cost / days_window × 30"
    # formulation collapsed to 0 when the current window covered only
    # a fraction of the baseline window (BUG 2).
    baseline_window = max(baseline.get("days_window", 7), 1)
    baseline_sessions = baseline.get("sessions_count", 0) or 0
    sessions_per_month = (baseline_sessions / baseline_window) * 30.0
    per_session_saving = max(before_cps - after_cps, 0)
    api_equivalent_savings_monthly = round(per_session_saving * sessions_per_month, 2)

    # Savings-gate: when the post-fix window has no sessions, per-turn
    # token attribution in `current` collapses to 0 (avg_tokens_per_turn
    # divides by total_rows). That makes baseline-minus-current "savings"
    # an attribution artifact, not a real reduction. Zero out savings
    # only — verdict is computed downstream from waste/cost pct_change
    # and remains untouched. See BURNCTL-DATA-1 for the orphan-waste-
    # events root cause that lets waste counts persist while session
    # rows do not.
    current_sessions = current.get("sessions_count", 0) or 0
    savings_unreliable_reason = None
    if current_sessions == 0:
        tokens_saved = 0
        api_equivalent_savings_monthly = 0.0
        savings_unreliable_reason = "no_current_sessions"

    # Costs that leave out an unpriced request cannot be compared: the missing
    # spend would read as a drop, i.e. as a saving.
    unpriced_before, unpriced_after = _unpriced_counts(
        conn, fix, baseline, current)
    cost_unknown = bool(unpriced_before or unpriced_after)
    if cost_unknown:
        api_equivalent_savings_monthly = None

    def _cost_delta(before, after, places):
        return {
            "before": None if unpriced_before else round(before, places),
            "after": None if unpriced_after else round(after, places),
            "pct_change": None if cost_unknown else _pct_change(before, after),
        }

    # Output multiplier
    if before_fpw > 0 and after_fpw > 0:
        improvement_multiplier = round(after_fpw / before_fpw, 2)
    else:
        improvement_multiplier = 1.0

    primary_metric = "window_efficiency" if plan_type in ("max", "pro") else "cost_usd"

    delta = {
        "plan_type": plan_type,
        "plan_cost_usd": plan_cost,
        "primary_metric": primary_metric,
        "days_elapsed": days_elapsed,
        "sessions_since_fix": sessions_since,
        "waste_events": {"before": total_before, "after": total_after,
                         "pct_change": _pct_change(total_before, total_after)},
        "floundering": _waste_delta("floundering"),
        "repeated_reads": _waste_delta("repeated_reads"),
        "deep_no_compact": _waste_delta("deep_no_compact"),
        "cost_outliers": _waste_delta("cost_outliers"),
        "waste_free_ratio": {"before": round(before_eff, 1),
                             "after": round(after_eff, 1),
                             "pct_change": _pct_change(before_eff, after_eff)},
        "tokens_saved": tokens_saved,
        "files_per_window": {"before": before_fpw, "after": after_fpw,
                             "pct_change": _pct_change(before_fpw, after_fpw)},
        "avg_cost_per_session": _cost_delta(before_cps, after_cps, 4),
        "cost_usd": _cost_delta(before_total_cost, after_total_cost, 2),
        "unpriced_rows": {"before": unpriced_before, "after": unpriced_after},
        "avg_turns_per_session": {"before": baseline.get("avg_turns_per_session", 0),
                                  "after": current.get("avg_turns_per_session", 0),
                                  "pct_change": _pct_change(
                                      baseline.get("avg_turns_per_session", 0),
                                      current.get("avg_turns_per_session", 0))},
        "api_equivalent_savings_monthly": api_equivalent_savings_monthly,
        "improvement_multiplier": improvement_multiplier,
    }

    # UX-3: pattern-scoped before/after so each fix renders its own
    # target pattern's movement, not the project-wide waste total.
    # Note: capture_baseline stores "cost_outlier" pattern under the
    # plural "cost_outliers" key; compensate here. Other patterns match
    # their key name exactly.
    _PATTERN_KEY_MAP = {"cost_outlier": "cost_outliers"}
    pattern = fix.get("waste_pattern") or ""
    pattern_key = _PATTERN_KEY_MAP.get(pattern, pattern)
    baseline_waste = baseline.get("waste_events") or {}
    current_waste = current.get("waste_events") or {}
    pb = baseline_waste.get(pattern_key)
    pa = current_waste.get(pattern_key)
    delta["pattern_before"] = pb
    delta["pattern_after"] = pa
    if pb and pb > 0 and pa is not None:
        delta["pattern_pct_change"] = round((pa - pb) / pb * 100, 1)
    else:
        delta["pattern_pct_change"] = None

    if savings_unreliable_reason is not None:
        delta["savings_unreliable_reason"] = savings_unreliable_reason

    verdict = determine_verdict(delta, plan_type, sessions_since)
    return delta, verdict, current


def determine_verdict(delta, plan_type, sessions_since):
    """Return 'improving' | 'worsened' | 'neutral' | 'insufficient_data'
    | 'cannot_compare'.

    cannot_compare comes before everything else: if any request on either side
    has no known cost, no verdict is given. Waste counts do not escape this,
    because cost_outlier events are themselves derived from cost.

    Directional checks run FIRST. insufficient_data is the
    fallthrough when sessions are low AND no threshold was
    crossed — not a pre-emptive gate. Fixes bug where fix 12
    (waste +40%, sessions=0) was rendered as insufficient_data.

    Plan-aware: max/pro use window efficiency as the primary
    signal; api uses raw cost. Waste events are always a valid
    trigger in both modes because reducing waste should help
    either metric.
    """
    unpriced = delta.get("unpriced_rows") or {}
    if unpriced.get("before") or unpriced.get("after"):
        return CANNOT_COMPARE

    waste_pct = delta["waste_events"]["pct_change"]
    if waste_pct <= -WASTE_IMPROVING_PCT:
        return "improving"
    if waste_pct >= WASTE_WORSENED_PCT:
        return "worsened"

    if plan_type in ("max", "pro"):
        # Cost+turns override: waste_free_ratio is a ratio
        # (waste_tokens / total_tokens). When a fix shrinks total_tokens
        # faster than waste_tokens (e.g. trimmed CLAUDE.md), the ratio
        # can degrade even though cost and turn count fell. Treat a
        # simultaneous drop in cost and avg_turns_per_session as
        # unambiguous improvement and short-circuit the ratio check.
        cost_pct = delta.get("cost_usd", {}).get("pct_change", 0) or 0
        turns_pct = delta.get("avg_turns_per_session", {}).get("pct_change", 0) or 0
        if cost_pct <= -20 and turns_pct <= -20:
            return "improving"
        eff_pct = (delta.get("waste_free_ratio")
                   or delta.get("effective_window_pct") or {}).get("pct_change", 0)
        if eff_pct >= WINDOW_IMPROVING_PCT:
            return "improving"
        if eff_pct <= -WINDOW_WORSENED_PCT:
            return "worsened"
    else:  # api
        cost_pct = delta["cost_usd"]["pct_change"]
        if cost_pct <= -COST_IMPROVING_PCT:
            return "improving"
        if cost_pct >= COST_WORSENED_PCT:
            return "worsened"

    # Fallthrough: no threshold crossed. Low sessions = honest shrug.
    if sessions_since < MIN_SESSIONS_FOR_VERDICT:
        return "insufficient_data"
    return "neutral"


def record_fix(conn, project, waste_pattern, title, fix_type, fix_detail):
    """Capture a baseline and persist a new fix row. Return (fix_id, baseline)."""
    if waste_pattern not in WASTE_PATTERNS:
        waste_pattern = "custom"
    if fix_type not in FIX_TYPES:
        fix_type = "other"
    baseline = capture_baseline(conn, project)
    fix_id = insert_fix(conn, project, waste_pattern, title, fix_type, fix_detail, baseline)
    return fix_id, baseline


def measure_fix(conn, fix_id):
    """Run a measurement for a fix and persist it. Returns
    (delta_json, verdict, metrics) or (None, 'not_found', None)."""
    delta, verdict, metrics = compute_delta(conn, fix_id)
    if delta is None:
        return None, verdict, None
    insert_fix_measurement(conn, fix_id, metrics, delta, verdict)
    # Promote to 'confirmed' once we have a durable improvement
    if verdict == "improving" and delta.get("days_elapsed", 0) >= CONFIRM_MIN_DAYS:
        update_fix_status(conn, fix_id, "confirmed")
    elif verdict == "worsened":
        update_fix_status(conn, fix_id, "applied")  # keep 'applied' on regression
    else:
        update_fix_status(conn, fix_id, "measuring")
    return _printable(delta), verdict, metrics


def auto_measure_pending():
    """Re-measure every fix currently in `measuring` status.

    Designed to be called from a hook or by `burnctl measure --auto`. Silent
    on errors so it never crashes a parent process. Returns a small summary
    dict for callers that want to print results.
    """
    summary = {"measured": 0, "improving": 0, "worsened": 0,
               "neutral": 0, "insufficient_data": 0, CANNOT_COMPARE: 0,
               "errors": 0}
    try:
        from db import get_conn, init_db
        init_db()
        conn = get_conn()
    except Exception:
        return summary

    try:
        cur = conn.cursor()
        try:
            rows = cur.execute(
                "SELECT id FROM fixes WHERE status='measuring'"
            ).fetchall()
        except sqlite3.OperationalError:
            conn.close()
            return summary

        for (fix_id,) in rows:
            try:
                delta, verdict, _ = measure_fix(conn, fix_id)
                summary["measured"] += 1
                if verdict in summary:
                    summary[verdict] += 1
            except Exception:
                summary["errors"] += 1
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return summary


# ─── Share card ──────────────────────────────────────────────────

def build_share_card(fix, latest_measurement):
    """Return a plain-text share card, plan-aware. See module docstring for
    the framing rules."""
    baseline = json.loads(fix["baseline_json"] or "{}")
    plan_type = baseline.get("plan_type", "max")
    plan_cost = baseline.get("plan_cost_usd", 0)
    project = fix["project"]
    pattern = fix["waste_pattern"] or ""
    pattern_label = WASTE_PATTERN_LABELS.get(pattern, pattern.replace("_", " "))
    title = fix["title"] or "(no title)"
    border = "─" * 46

    lines = [border, "Fixed a Claude Code waste pattern with burnctl", ""]
    lines.append(f"Project: {project}")
    lines.append(f"Issue: {pattern_label}")
    lines.append(f"Fix: {title}")
    lines.append("")

    if not latest_measurement:
        lines.append("(No measurements yet — run `cli.py measure` after ≥7 days.)")
        lines.append("")
        lines.append("Detected by burnctl — github.com/pnjegan/burnctl")
        lines.append(border)
        return "\n".join(lines)

    delta = json.loads(latest_measurement.get("delta_json") or "{}")
    current_metrics = json.loads(latest_measurement.get("metrics_json") or "{}")
    days = delta.get("days_elapsed", 0)
    if "unpriced_rows" not in delta:
        # Stored by an older version, and callers pass no connection.
        conn = get_conn()
        if conn is not None:
            try:
                _recheck_stored(conn, fix, baseline,
                                {"delta": delta, "metrics": current_metrics})
            finally:
                conn.close()

    # UX-3: pattern-scoped before/after replaces project-total waste line.
    # If pattern data isn't available (null waste_pattern, missing metrics),
    # omit the events line entirely — public share cards should degrade
    # gracefully rather than show "None → None".
    pb, pa, pct = _pattern_scoped_delta(pattern, baseline, current_metrics)

    lines.append(f"Before → After ({days} days):")
    if pb is not None and pa is not None:
        pct_s = f" ({_signed(pct)}%)" if pct is not None else ""
        lines.append(f"• {pattern_label} events: {pb} → {pa}{pct_s}")

    unpriced = delta.get("unpriced_rows") or {}
    n_unpriced = (unpriced.get("before") or 0) + (unpriced.get("after") or 0)
    if n_unpriced:
        lines.append(f"• Cost: cannot compare ({n_unpriced} request(s) of unknown cost)")

    if plan_type in ("max", "pro"):
        eff = delta.get("waste_free_ratio") or delta.get("effective_window_pct", {})
        lines.append(f"• Window efficiency: {eff.get('before', 0)}% → {eff.get('after', 0)}% useful tokens")
        lines.append("")
        # UX-3: project-scoped ROI claim removed. Baseline aggregates the
        # whole project's sessions, so per-fix dollar attribution isn't
        # supportable. Honest framing: same plan, observation only.
        lines.append(f"Same ${plan_cost:.0f}/mo plan · project-level observation")
    elif not n_unpriced:  # api
        cps = delta.get("avg_cost_per_session", {})
        monthly = delta.get("api_equivalent_savings_monthly", 0)
        lines.append(f"• Cost per session: ${cps.get('before', 0):.2f} → ${cps.get('after', 0):.2f} ({_signed(cps.get('pct_change', 0))}%)")
        lines.append(f"• Monthly savings: ~${monthly:.0f}/mo")

    lines.append("")
    lines.append("Detected by burnctl — github.com/pnjegan/burnctl")
    lines.append(border)
    return "\n".join(lines)


def _signed(pct):
    """Format a percent change with an explicit sign."""
    return f"+{pct:.0f}" if pct > 0 else f"{pct:.0f}"


# ─── Aggregation helpers used by API/CLI/UI ──────────────────────

def _pattern_scoped_delta(pattern, baseline, current_metrics):
    """UX-3: derive (pattern_before, pattern_after, pattern_pct_change)
    from baseline_json + latest metrics_json. Keeps compute_delta's
    additive field but also makes the values available at JSON-
    serialize time for fixes whose stored delta_json predates UX-3."""
    if not pattern or not baseline or not current_metrics:
        return None, None, None
    # Pluralization quirk: capture_baseline stores "cost_outlier" under
    # the "cost_outliers" waste_events key.
    _MAP = {"cost_outlier": "cost_outliers"}
    key = _MAP.get(pattern, pattern)
    baseline_waste = baseline.get("waste_events") or {}
    current_waste = current_metrics.get("waste_events") or {}
    pb = baseline_waste.get(key)
    pa = current_waste.get(key)
    if pb and pb > 0 and pa is not None:
        pct = round((pa - pb) / pb * 100, 1)
    else:
        pct = None
    return pb, pa, pct


def fix_with_latest(conn, fix_id):
    """Return a fix dict with baseline parsed, measurements list, and
    a top-level `latest` measurement shortcut."""
    fix = get_fix(conn, fix_id)
    if not fix:
        return None
    fix["baseline"] = json.loads(fix.pop("baseline_json") or "{}")
    measurements = get_fix_measurements(conn, fix_id)
    for m in measurements:
        m["metrics"] = json.loads(m.pop("metrics_json") or "{}")
        m["delta"] = json.loads(m.pop("delta_json") or "{}")
    withdrawn = [_recheck_stored(conn, fix, fix["baseline"], m)
                 for m in measurements]
    fix["measurements"] = measurements
    fix["latest"] = measurements[-1] if measurements else None
    if withdrawn and withdrawn[-1] and fix["status"] == "confirmed":
        fix["status"] = "measuring"  # nothing left that confirms it
    pb, pa, pct = _pattern_scoped_delta(
        fix.get("waste_pattern"), fix["baseline"],
        fix["latest"]["metrics"] if fix["latest"] else None,
    )
    fix["pattern_before"] = pb
    fix["pattern_after"] = pa
    fix["pattern_pct_change"] = pct
    return fix


def all_fixes_with_latest(conn):
    rows = get_all_fixes(conn)
    out = []
    for r in rows:
        r["baseline"] = json.loads(r.pop("baseline_json") or "{}")
        latest = get_latest_fix_measurement(conn, r["id"])
        if latest:
            latest["metrics"] = json.loads(latest.pop("metrics_json") or "{}")
            latest["delta"] = json.loads(latest.pop("delta_json") or "{}")
            if (_recheck_stored(conn, r, r["baseline"], latest)
                    and r["status"] == "confirmed"):
                r["status"] = "measuring"  # nothing left that confirms it
        r["latest"] = latest
        pb, pa, pct = _pattern_scoped_delta(
            r.get("waste_pattern"), r["baseline"],
            latest["metrics"] if latest else None,
        )
        r["pattern_before"] = pb
        r["pattern_after"] = pa
        r["pattern_pct_change"] = pct
        out.append(r)
    return out

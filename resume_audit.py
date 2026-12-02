"""burnctl resume-audit — detect cache-bust signals from JSONL.

Reads ~/.claude/projects/*.jsonl directly (not the DB) so we can see
the per-turn TTL allocation that the DB doesn't preserve.

Cache-bust signals (cross-checked against community analyses):
  1. ephemeral_5m_input_tokens dominates ephemeral_1h_input_tokens
     → server gave 5-minute TTL → cache expires fast → re-cached on every pause
  2. cache_read_input_tokens near zero despite multi-turn input
     → cache miss → full context rebuild each turn

Sources:
  github.com/cnighswonger/claude-code-cache-fix (TTL-allocation analysis)
  github.com/ArkNill/claude-code-hidden-problem-analysis
  GitHub anthropics/claude-code issue #46829 (cache TTL regression)

Pure stdlib. No DB dependency.
"""

import json
import os
import glob
from collections import defaultdict
from datetime import datetime, timezone

import pricing

# Cost comes from pricing.py and the model each transcript actually records.
# There used to be one module-level SONNET_INPUT_PER_TOKEN here, applied to
# every session regardless of the model that ran: it was the sonnet-4-6 rate,
# so a Haiku 5.5 subagent was costed 30x high while the comment claimed to
# "deliberately under-estimate".


def _strip_project_prefix(project_dir):
    """Encoded cwd directory -> display-friendly project name."""
    for prefix in ("-root-projects-", "-home-projects-",
                   "-home-Users-", "-Users-"):
        if project_dir.startswith(prefix):
            return project_dir[len(prefix):]
    return project_dir.lstrip("-") or "unknown"


def _session_identity(fpath):
    """(project, is_subagent, agent_id) for one transcript path.

    Claude Code stores a main session at
        ~/.claude/projects/<encoded-cwd>/<session-uuid>.jsonl
    and a subagent run two levels deeper, at
        ~/.claude/projects/<encoded-cwd>/<parent-uuid>/subagents/agent-<hash>.jsonl

    Taking basename(dirname(path)) therefore returned the literal string
    "subagents" for every subagent transcript, throwing away BOTH the project
    (two levels above that directory) and the agent identity (the filename) --
    which is why every flagged session in the audit read as project
    "subagents". A subagent keeps its parent's project and carries its own id.
    """
    d = os.path.dirname(fpath)
    is_subagent = os.path.basename(d) == "subagents"
    if is_subagent:
        project_dir = os.path.basename(os.path.dirname(os.path.dirname(d)))
        agent_id = os.path.basename(fpath)[:-len(".jsonl")]
    else:
        project_dir = os.path.basename(d)
        agent_id = None
    return _strip_project_prefix(project_dir), is_subagent, agent_id


def _record_timestamp(d):
    """Best-effort extraction of a unix-second timestamp from a JSONL record."""
    for ts_field in ("timestamp", "created_at"):
        raw = d.get(ts_field)
        if isinstance(raw, (int, float)) and raw > 1e9:
            return raw / 1000 if raw > 1e12 else raw
        if isinstance(raw, str):
            try:
                return datetime.fromisoformat(
                    raw.replace("Z", "+00:00")
                ).timestamp()
            except ValueError:
                continue
    return None


def scan_jsonl_for_cache_health(days=30):
    """Walk ~/.claude/projects/ JSONL files, aggregate per-session totals."""
    cutoff_ts = datetime.now(timezone.utc).timestamp() - (days * 86400)
    base = os.path.expanduser("~/.claude/projects/")
    files = glob.glob(f"{base}/**/*.jsonl", recursive=True)

    sessions = defaultdict(lambda: {
        "project": "unknown",
        "is_subagent": False,
        "agent_id": None,
        "total_input": 0,
        "total_output": 0,
        "cache_read": 0,
        "cache_5m": 0,
        "cache_1h": 0,
        "turns": 0,
        "first_ts": None,
        # {model string: {"5m": tokens, "1h": tokens}} -- cache creation is
        # priced per model, so it is kept per model rather than summed blind.
        "creation_by_model": defaultdict(lambda: {"5m": 0, "1h": 0}),
    })

    for fpath in files:
        project, is_subagent, agent_id = _session_identity(fpath)
        session_id = os.path.basename(fpath).replace(".jsonl", "")
        try:
            with open(fpath, "r", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    ts = _record_timestamp(d)
                    if ts is not None and ts < cutoff_ts:
                        continue

                    msg = d.get("message", {}) if isinstance(d, dict) else {}
                    usage = (msg.get("usage")
                             if isinstance(msg, dict) else None) or d.get("usage")
                    if not isinstance(usage, dict):
                        continue

                    s = sessions[session_id]
                    s["project"] = project
                    s["is_subagent"] = is_subagent
                    s["agent_id"] = agent_id
                    if ts is not None and (s["first_ts"] is None or ts < s["first_ts"]):
                        s["first_ts"] = ts

                    s["total_input"] += int(usage.get("input_tokens") or 0)
                    s["total_output"] += int(usage.get("output_tokens") or 0)
                    s["cache_read"] += int(usage.get("cache_read_input_tokens") or 0)
                    s["turns"] += 1

                    cc = usage.get("cache_creation")
                    if isinstance(cc, dict):
                        c5 = int(cc.get("ephemeral_5m_input_tokens") or 0)
                        c1 = int(cc.get("ephemeral_1h_input_tokens") or 0)
                        s["cache_5m"] += c5
                        s["cache_1h"] += c1
                        model = (msg.get("model") if isinstance(msg, dict) else None) \
                            or d.get("model") or "unknown"
                        if c5 or c1:
                            s["creation_by_model"][str(model)]["5m"] += c5
                            s["creation_by_model"][str(model)]["1h"] += c1
        except (IOError, OSError):
            continue

    return dict(sessions)


def cache_write_premium(creation_by_model):
    """(usd, unpriced_models) for a session's cache creation.

    The figure is the premium actually billed for CREATING these cache entries
    over what reading the same tokens back from cache would have cost:

        premium = sum over (model, ttl) of
                  tokens * (cache_write_rate(model, ttl) - cache_read_rate(model))

    Every term is a recorded token count times a published rate from
    pricing.py. There is no modelled counterfactual and no flat haircut: the
    previous formula priced cache READS at the full uncached input rate and
    then halved the result, which is two invented numbers on top of a wrong
    rate. A model pricing.py cannot price is returned rather than guessed, so
    the caller can say so instead of showing a figure that omits it.
    """
    usd = 0.0
    unpriced = []
    for model, by_ttl in creation_by_model.items():
        model_id = pricing.normalise_model(model)
        if model_id is None:
            unpriced.append(model)
            continue
        read_rate = pricing.cache_read_rate(model_id)
        for ttl, tokens in by_ttl.items():
            if tokens:
                write_rate = pricing.cache_write_rate(model_id, ttl)
                usd += tokens / 1_000_000 * (write_rate - read_rate)
    return usd, unpriced


def analyze_cache_health(sessions):
    """Classify sessions by cache-bust signal severity."""
    busted = []
    healthy = []

    for sid, s in sessions.items():
        # Total input processed across all pathways (uncached + cache-read + new-cache)
        total_processed = (
            s["total_input"] + s["cache_read"] + s["cache_5m"] + s["cache_1h"]
        )

        if total_processed < 1000 or s["turns"] < 2:
            continue  # too small to draw a conclusion

        total_cache_creation = s["cache_5m"] + s["cache_1h"]
        # Fraction of all input bytes that arrived via cache_read (true hit rate)
        cache_read_ratio = s["cache_read"] / max(total_processed, 1)
        ttl_5m_ratio = (
            s["cache_5m"] / max(total_cache_creation, 1)
            if total_cache_creation > 0 else 0.0
        )

        signals = []
        severity = "ok"

        # 5m TTL dominance alone is not actionable — a session with 90%+
        # cache hit rate is healthy even if the TTL is short. Only flag
        # when the short TTL is actually hurting us (hit rate < 50%).
        #
        # The wording states only what the counters show. It used to say
        # "rebuilding context on pause", which attributes the miss to a human
        # pausing or resuming — and every session this signal can fire on is a
        # subagent run (Claude Code gives subagents the 5-minute TTL and main
        # sessions the 1-hour one), spawned fresh and never resumed.
        if (
            total_cache_creation > 5000
            and ttl_5m_ratio > 0.85
            and cache_read_ratio < 0.50
        ):
            signals.append(
                f"Cache TTL: {ttl_5m_ratio*100:.0f}% of cache writes on the "
                f"5-minute TTL, and only {cache_read_ratio*100:.1f}% of input "
                f"arrived from cache (written, then mostly not read back)"
            )
            severity = "high"

        if cache_read_ratio < 0.05 and total_processed > 10000:
            signals.append(
                f"Cache hit rate: {cache_read_ratio*100:.1f}% of input arrived "
                f"from cache (<5%: context re-sent rather than read back)"
            )
            severity = "high" if severity == "ok" else severity

        # Cost for EVERY session the signals flag, from the models actually
        # recorded. There used to be a second, stricter gate here
        # (cache_read_ratio < 0.3) while the flag gate was < 0.50, so any
        # session in the 0.30-0.50 band was reported "high" and costed at
        # exactly $0.0000 — 9 of the 13 sessions in the audit.
        creation_by_model = dict(s["creation_by_model"])
        extra_cost_usd, unpriced = cache_write_premium(creation_by_model)
        cost_note = None
        if unpriced:
            names = ", ".join(sorted(set(unpriced)))
            if extra_cost_usd > 0:
                cost_note = (f"excludes cache writes on {names} — not in "
                             f"burnctl's price table")
            else:
                extra_cost_usd = None
                cost_note = (f"no figure: {names} is not in burnctl's price "
                             f"table (pricing.py)")
        elif not creation_by_model:
            cost_note = ("no figure: this session created no cache entries, "
                         "so there is no cache-write premium to price")

        entry = {
            "session_id": sid,
            "project": s["project"],
            "is_subagent": s["is_subagent"],
            "agent_id": s["agent_id"],
            "first_seen": (
                datetime.fromtimestamp(s["first_ts"]).strftime("%Y-%m-%d %H:%M")
                if s["first_ts"] else "unknown"
            ),
            "total_processed": total_processed,
            "cache_read": s["cache_read"],
            "cache_read_pct": round(cache_read_ratio * 100, 1),
            "cache_5m": s["cache_5m"],
            "cache_1h": s["cache_1h"],
            "ttl_5m_pct": round(ttl_5m_ratio * 100, 1),
            "turns": s["turns"],
            "models": {m: by["5m"] + by["1h"] for m, by in creation_by_model.items()},
            "extra_cost_usd": (round(extra_cost_usd, 6)
                               if extra_cost_usd is not None else None),
            "cost_note": cost_note,
            "signals": signals,
            "severity": severity,
        }

        if signals:
            busted.append(entry)
        else:
            healthy.append(entry)

    busted.sort(key=lambda x: x["extra_cost_usd"] or 0.0, reverse=True)
    return busted, healthy


def _money(usd):
    """4dp, but never print $0.0000 for a non-zero figure."""
    if usd is None:
        return None
    if 0 < usd < 0.0001:
        return "<$0.0001"
    return f"${usd:.4f}"


def fix_lines(version, severity, interceptor_installed, flagged_main):
    """The "Fixes" block, numbered, carrying only advice that applies.

    It used to print all four lines unconditionally, which contradicted
    burnctl's own policy in two places and misdirected in a third:

      - version_check.py surfaces the update advice only for a version it
        classifies critical/warning, or when it cannot detect one at all.
      - version_check.py:149-162 surfaces the interceptor only `elif bad or
        not version`, with the comment that on a clean version "mentioning the
        interceptor just confuses users". Same rule here.
      - "/clear instead of --resume" only addresses a session a human could
        resume. A subagent run is spawned fresh and never resumed, so the line
        is shown only when a MAIN session was flagged.
    """
    from version_check import CACHE_FIX_REPO
    advise_version = severity in ("critical", "warning") or not version
    lines = []
    n = 0
    if advise_version:
        n += 1
        lines.append(f"  {n}. Update Claude Code:  npm update -g @anthropic-ai/claude-code")
    if advise_version and not interceptor_installed:
        n += 1
        lines.append(f"  {n}. Install cache-fix interceptor:")
        lines.append(f"       {CACHE_FIX_REPO}")
    n += 1
    lines.append(f"  {n}. Run `burnctl version-check` to confirm your CC version")
    if flagged_main:
        n += 1
        lines.append(f"  {n}. Use /clear instead of --resume to start fresh sessions "
                     f"({flagged_main} flagged session(s) are main sessions a human "
                     f"can resume)")
    return lines


def run_resume_audit(days=30):
    print(f"\nburnctl resume-audit  (last {days} days)")
    print("=" * 58)
    print("Scanning JSONL files for cache-bust signals...")
    print("Signals: 5-minute TTL domination, low cache hit rate")
    print()

    sessions = scan_jsonl_for_cache_health(days)
    if not sessions:
        print("No sessions found in ~/.claude/projects/ for the lookback window.")
        return

    busted, healthy = analyze_cache_health(sessions)
    total = len(busted) + len(healthy)

    if not busted:
        print(f"✓ No cache-bust signals across {total} sessions analyzed.")
        print("  Cache appears to be working normally.")
        return

    n_sub = sum(1 for s in busted if s["is_subagent"])
    n_main = len(busted) - n_sub
    costed = [s["extra_cost_usd"] for s in busted if s["extra_cost_usd"] is not None]
    total_extra = sum(costed)

    # Who was flagged is the first thing to say: in the 2026-12-01 audit all 13
    # were subagent runs, which changes what the numbers mean and which of the
    # fixes below can apply at all.
    print(f"⚠️  {len(busted)} session(s) with cache-bust signals "
          f"(of {total} analyzed) — {n_sub} subagent, {n_main} main\n")

    for s in busted[:10]:
        sev_icon = "🔴" if s["severity"] == "high" else "🟡"
        who = f"{s['project']} · subagent {s['agent_id']}" if s["is_subagent"] \
            else f"{s['project']} · session {s['session_id']}"
        print(f"  {sev_icon} [{s['first_seen']}] {who}")
        print(f"     Input processed: {s['total_processed']:,} tokens | "
              f"Cache hit: {s['cache_read_pct']}% | "
              f"5m TTL: {s['ttl_5m_pct']}%")
        if s["models"]:
            print(f"     Cache written by: "
                  + ", ".join(f"{m} ({t:,} tok)" for m, t in sorted(s["models"].items())))
        for sig in s["signals"]:
            print(f"     → {sig}")
        # Every flagged session carries a figure or states why it has none.
        if s["extra_cost_usd"]:
            print(f"     Cache-write premium (measured): {_money(s['extra_cost_usd'])}")
            if s["cost_note"]:
                print(f"     ({s['cost_note']})")
        else:
            print(f"     Cache-write premium: {s['cost_note']}")
        print()

    if len(busted) > 10:
        print(f"  ... and {len(busted) - 10} more sessions\n")

    print("=" * 58)
    if total_extra > 0:
        print(f"Cache-write premium across the flagged sessions: ${total_extra:.4f}")
        print(f"(measured: recorded cache-creation tokens priced from pricing.py "
              f"at the model each transcript records, source date "
              f"{pricing.SOURCE_DATE} — the premium billed for writing those "
              f"entries over reading the same tokens back)")
    if len(costed) < len(busted):
        print(f"{len(busted) - len(costed)} flagged session(s) carry no figure — "
              f"see the per-session reason above.")
    print()

    from version_check import (check_cache_fix_installed, classify_version,
                               get_claude_version)
    version, _source = get_claude_version()
    severity, _reason = classify_version(version) if version else (None, None)
    installed, _path = check_cache_fix_installed()
    lines = fix_lines(version, severity, installed, n_main)
    if lines:
        print("Fixes:")
        for line in lines:
            print(line)
        print()


if __name__ == "__main__":
    import sys
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    run_resume_audit(days)

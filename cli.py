#!/usr/bin/env python3
"""burnctl — CLI entry point."""

import sys
import os
import csv
import json
import time
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _version import VERSION
from config import BURNCTL_HOST, BURNCTL_PORT
from db import (
    init_db, get_conn, get_insights, get_session_count, get_db_size_mb,
    get_accounts_config, get_claude_ai_accounts_all, get_latest_claude_ai_snapshot,
    get_setting, set_setting, get_project_map_config, sync_project_map_from_config,
    UnusableDatabase, unusable_db_message,
)


# The prose around the generated command list. The list itself is rendered
# from COMMANDS (bottom of this file) by render_help(), so there is no second
# copy to drift: this file used to carry a 60-line HELP_TEXT that had fallen 8
# commands behind the dispatch, while bin/burnctl.js carried a third list that
# was 14 behind.
HELP_HEADER = f"""
burnctl v{VERSION} — personal Claude usage dashboard

Commands:"""

HELP_FOOTER = """
Paste the dashboard_key into the browser prompt the first time an admin
button fails — it's saved to localStorage and reused.

Local:       http://localhost:8080
Self-hosted: ssh -L 8080:localhost:8080 user@YOUR_HOST
"""
from scanner import scan_all, start_periodic_scan
from analyzer import (
    account_metrics, project_metrics, window_intelligence,
    trend_metrics, compaction_metrics, model_rightsizing,
    compute_efficiency_score,
)
from insights import generate_insights
from server import start_server

# v5 clean-arch: claude.ai consumer-endpoint polling and credential setup were
# removed. claude_ai_tracker now exposes only in-memory status getters, which
# the dashboard imports directly — cli.py no longer needs anything from it.

# The dashboard's single-instance lock. BURNCTL_PIDFILE overrides the
# location; the default is unchanged, so a running daemon, deploy.sh and pm2
# are unaffected. The override exists because /tmp is OUTSIDE a test sandbox:
# the live daemon's pidfile made a sandboxed `dashboard` exit "already
# running" before it reached the DB, which is why its unusable-DB path went
# unverified in the 2026-12-02 review.
_PIDFILE = os.environ.get("BURNCTL_PIDFILE") or "/tmp/burnctl.pid"
_pid_lock_handle = None


def _cleanup_pidfile():
    """Module-level pidfile remover — called by atexit AND the SIGTERM
    handler so the file is removed on both clean exit and signal-triggered
    termination."""
    try:
        if os.path.exists(_PIDFILE):
            os.unlink(_PIDFILE)
    except OSError:
        pass


def _acquire_pid_lock():
    """Prevent a second cli.py dashboard from starting. Returns the open
    file handle; fcntl.flock is released only when the handle is closed
    (process exit). Open in 'a+' mode so the file isn't truncated before
    the lock attempt — the losing process needs to read the winner's PID.

    v3.3: installs a SIGTERM handler that calls sys.exit(0) so atexit
    cleanup fires on `kill <pid>`. Before this, atexit only ran on clean
    Python interpreter exit — SIGTERM left the pidfile stale (BUG-M05).
    """
    import fcntl as _fcntl
    import atexit as _atexit
    import signal as _signal
    pf = open(_PIDFILE, "a+")
    try:
        _fcntl.flock(pf, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except BlockingIOError:
        pf.seek(0)
        existing = pf.read().strip() or "?"
        pf.close()
        print(f"burnctl already running (pid {existing}). "
              f"Kill it first or rm {_PIDFILE}", file=sys.stderr)
        raise SystemExit(1)

    # Won the lock — truncate and write our pid
    pf.seek(0)
    pf.truncate()
    pf.write(str(os.getpid()))
    pf.flush()

    _atexit.register(_cleanup_pidfile)

    # SIGTERM handler: exit cleanly so atexit fires and pidfile is removed.
    # (SIGKILL cannot be caught — pidfile will still leak there; next
    # starter's flock succeeds anyway because kernel releases the lock.)
    def _on_sigterm(signum, frame):
        _cleanup_pidfile()
        sys.exit(0)

    try:
        _signal.signal(_signal.SIGTERM, _on_sigterm)
    except (ValueError, OSError):
        # signal.signal() fails in non-main threads; ignore if we're
        # somehow called from one (shouldn't happen in cmd_dashboard).
        pass

    return pf


def _is_port_free(port):
    """True if 127.0.0.1:port can be bound right now. Mirrors the probe
    used in bin/burnctl.js::isPortFree — actually attempt the bind so
    the result reflects current kernel state, not a stale cache."""
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
    except OSError:
        return False
    finally:
        s.close()
    return True


def _pick_free_port(start, end):
    """Return the first free port in [start, end] inclusive, or None.
    Matches bin/burnctl.js::findFreePort(8080, 8090)."""
    for p in range(start, end + 1):
        if _is_port_free(p):
            return p
    return None


def cmd_dashboard(skip_init=False):
    global _pid_lock_handle
    # Validate the DB BEFORE taking the single-instance lock or a port: an
    # unusable DB is reported by main()'s one handler, and a start that cannot
    # succeed should not first claim a lock and a port. An absent DB is not a
    # failure -- init_db() creates it.
    from db import connect_existing, resolved_db_path
    _db = resolved_db_path()
    if _db is not None:
        connect_existing(_db).close()

    _pid_lock_handle = _acquire_pid_lock()

    import argparse
    parser = argparse.ArgumentParser(prog="burnctl dashboard", add_help=False)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--skip-init", action="store_true")
    args = parser.parse_args(sys.argv[2:])

    # Port selection — match bin/burnctl.js semantics exactly.
    # Explicit --port: try once, exit with hint if busy (burnctl.js:215-217).
    # Default port: scan 8080..8090 (burnctl.js:221).
    explicit_port = any(
        a == "--port" or a.startswith("--port=") for a in sys.argv[2:]
    )
    if explicit_port:
        if not _is_port_free(args.port):
            print(
                f"Port {args.port} is in use. Try: burnctl dashboard --port {args.port + 1}",
                file=sys.stderr,
            )
            sys.exit(1)
    else:
        chosen = _pick_free_port(8080, 8090)
        if chosen is None:
            print(
                "No free port found in 8080-8090. Try: burnctl dashboard --port <N>",
                file=sys.stderr,
            )
            sys.exit(1)
        if chosen != args.port:
            print(f"Port {args.port} busy, using {chosen}", file=sys.stderr)
        args.port = chosen

    MAX_RESTARTS = 5
    restart_count = 0
    restart_delay = 5  # seconds

    while restart_count <= MAX_RESTARTS:
        try:
            if _run_dashboard(args.port, args.no_browser, args.skip_init or skip_init):
                # The setup wizard ran; now serve. Remembered here so that a
                # failed start retries serving instead of asking again.
                skip_init = True
                continue
            break  # clean exit
        except KeyboardInterrupt:
            print("\nburnctl stopped.")
            break
        except UnusableDatabase:
            # Not transient: five restarts cannot make a corrupt file
            # readable, and the loop would have exited 0 after "crashed 5
            # times" without ever naming the real cause.
            raise
        except Exception as e:
            restart_count += 1
            if restart_count > MAX_RESTARTS:
                print(f"burnctl crashed {MAX_RESTARTS} times. Giving up.")
                print(f"Last error: {e}")
                print(f"Check logs: tail /tmp/burnctl.log")
                break
            print(f"burnctl crashed (attempt {restart_count}/{MAX_RESTARTS}): {e}")
            print(f"Restarting in {restart_delay} seconds...")
            time.sleep(restart_delay)
            restart_delay = min(restart_delay * 2, 60)


def _run_dashboard(port=8080, no_browser=False, skip_init=False):
    init_db()
    rows = scan_all()

    conn = get_conn()
    n = generate_insights(conn)
    total = get_session_count(conn)
    db_mb = get_db_size_mb()
    accounts = get_accounts_config(conn)

    # First-run detection: no sessions or only default account label. Neither
    # says the wizard has not run -- its own defaults save "Personal (Max)",
    # and it can be answered before any session exists -- so a finished wizard
    # records that it finished (cmd_init) and is not started again from here.
    accounts_customized = any(
        v.get("label") != "Personal (Max)" for v in accounts.values()
    )
    setup_done = get_setting(conn, SETUP_COMPLETED_KEY) == "1"
    if not skip_init and not setup_done and (
            total == 0 or (len(accounts) <= 1 and not accounts_customized)):
        conn.close()
        print("First run detected. Running setup wizard...", flush=True)
        print("(Skip with: python3 cli.py dashboard --skip-init)", flush=True)
        print(flush=True)
        # This process already holds the single-instance lock, so go back to
        # cmd_dashboard to serve; a second dashboard would be refused.
        cmd_init(start_dashboard=False)
        return True

    conn.close()

    url_str = f"localhost:{port}"
    n_accts = f"{len(accounts)} configured"
    db_str = f"{db_mb}MB"

    print(flush=True)
    print("  ╔══════════════════════════════╗", flush=True)
    print(f"  ║  burnctl v{VERSION:<17s}║", flush=True)
    print("  ╠══════════════════════════════╣", flush=True)
    print(f"  ║  Records  : {total:<17,}║", flush=True)
    print(f"  ║  Accounts : {n_accts:<17s}║", flush=True)
    print(f"  ║  DB       : {db_str:<17s}║", flush=True)
    print(f"  ║  URL      : {url_str:<17s}║", flush=True)
    print("  ╚══════════════════════════════╝", flush=True)
    print(flush=True)
    def _is_headless():
        import platform as _plat
        if _plat.system() in ("Windows", "Darwin"):
            return False
        return not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY")

    if not no_browser and not _is_headless():
        import threading, webbrowser
        threading.Thread(
            target=lambda: (time.sleep(1.5), webbrowser.open(f"http://localhost:{port}")),
            daemon=True,
        ).start()

    if _is_headless():
        print("  Headless server detected — no browser auto-open", flush=True)
        print(f"  To view dashboard, run on your local machine:", flush=True)
        dashboard_host = BURNCTL_HOST if BURNCTL_HOST and BURNCTL_HOST != "localhost" else "YOUR_HOST"
        print(f"    ssh -L {port}:localhost:{port} user@{dashboard_host}", flush=True)
        print(f"  Then open: http://localhost:{port}", flush=True)
    elif BURNCTL_HOST and BURNCTL_HOST != "localhost":
        print(f"  Self-hosted: ssh -L {port}:localhost:{port} user@{BURNCTL_HOST}", flush=True)
        print(f"  Then open http://localhost:{port} in your browser.", flush=True)
    else:
        print(f"  Open http://localhost:{port} in your browser.", flush=True)
    print(flush=True)

    start_periodic_scan(interval_seconds=300)
    # v5 clean-arch: no claude.ai polling on startup. The local-JSONL scan
    # above is the only background collector; browser data arrives via the
    # no-cookie extension POSTing to /api/extension/samples.

    start_server(port=port)


SETUP_COMPLETED_KEY = "setup_completed"

PLAN_DEFAULTS = {
    "max": ("max", 100.0, 1_000_000),
    "pro": ("pro", 20.0, 0),
    "api": ("api", 0.0, 0),
    "team": ("api", 0.0, 0),
    "free": ("pro", 0.0, 0),
}


def _detect_from_credentials():
    """Read ~/.claude/.credentials.json and return (plan, email) or (None, None).
    Only inspects subscriptionType + the JWT sub/email claims — never logs the
    access token or prints raw fields."""
    import base64
    path = os.path.expanduser("~/.claude/.credentials.json")
    if not os.path.exists(path):
        return None, None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None, None
    oauth = data.get("claudeAiOauth") or {}
    sub = (oauth.get("subscriptionType") or "").lower() or None

    # Best-effort email extraction from the JWT access token (middle segment).
    email = None
    token = oauth.get("accessToken") or ""
    if token.count(".") == 2:
        try:
            payload_b64 = token.split(".")[1]
            payload_b64 += "=" * (-len(payload_b64) % 4)
            payload = json.loads(base64.urlsafe_b64decode(payload_b64))
            email = payload.get("email") or payload.get("sub") or None
            if email and "@" not in str(email):
                email = None
        except Exception:
            email = None
    return sub, email


# v5 clean architecture: _read_oauth_credentials() was REMOVED. It existed
# only to hand the OAuth accessToken to the (now-deleted) tier-2 plan lookup
# that hit the claude.ai consumer account endpoint. Plan detection is now
# local-only.


def _detect_plan_two_tier():
    """Plan detection for first-run UX — local only.

    Reads subscriptionType/email from ~/.claude/.credentials.json
    (`_detect_from_credentials()`). Fast, offline, credential-free.

    v5 clean architecture: the former tier 2 (a network call to the
    claude.ai consumer account endpoint with the OAuth Bearer token)
    was REMOVED. burnctl no longer calls claude.ai's consumer API at all.
    If the local credentials file doesn't reveal the plan, we simply fall
    through to the interactive wizard question.

    Returns (plan, email) — either may be None. Never raises.
    """
    plan, email = _detect_from_credentials()
    if plan and plan in PLAN_DEFAULTS:
        return plan, email
    return None, email


def cmd_init(start_dashboard=True):
    """Interactive first-run setup wizard. Skips questions that can be
    auto-detected from ~/.claude/.credentials.json."""
    init_db()
    conn = get_conn()

    print(flush=True)
    print("  burnctl Setup", flush=True)
    print("  " + "-" * 40, flush=True)

    detected_plan, detected_email = _detect_plan_two_tier()
    plan = cost = tokens = None
    name = None
    if detected_plan and detected_plan in PLAN_DEFAULTS:
        plan, cost, tokens = PLAN_DEFAULTS[detected_plan]
        who = detected_email or "your Claude account"
        print(f"  Detected: {who} ({detected_plan.title()} plan)", flush=True)
        try:
            resp = input("  Is this correct? [Y/n]: ").strip().lower()
        except EOFError:
            resp = ""
        if resp and resp not in ("y", "yes", ""):
            plan = cost = tokens = None  # fall back to wizard
        else:
            # Auto-name from email local-part, else "Personal"
            if detected_email and "@" in detected_email:
                name = detected_email.split("@")[0].title()
            else:
                name = "Personal"

    if plan is None:
        print("  Answer 3 questions to configure your dashboard.", flush=True)
        print(flush=True)

        # Question 1: Plan type
        print("  1. What Claude plan are you on?", flush=True)
        print("     [1] Max  ($100/mo — 1M tokens/5hr window)", flush=True)
        print("     [2] Pro  ($20/mo  — message-based limits)", flush=True)
        print("     [3] API  (pay per token)", flush=True)
        print("     [4] Team (API with org billing)", flush=True)
        try:
            choice = input("     Enter 1-4: ").strip()
        except EOFError:
            choice = "1"
        plan_map = {
            "1": PLAN_DEFAULTS["max"],
            "2": PLAN_DEFAULTS["pro"],
            "3": PLAN_DEFAULTS["api"],
            "4": PLAN_DEFAULTS["api"],
        }
        plan, cost, tokens = plan_map.get(choice, PLAN_DEFAULTS["max"])

        # Question 1b: Monthly cost (if API)
        if plan == "api":
            try:
                cost_input = input("     Monthly API spend (approx $): ").strip()
                cost = float(cost_input)
            except (ValueError, EOFError):
                cost = 0.0

    if name is None:
        # Question 2: Show detected projects
        print(flush=True)
        print("  2. Detected Claude Code projects:", flush=True)
        projects = conn.execute(
            "SELECT project, COUNT(*) as sessions "
            "FROM sessions GROUP BY project "
            "ORDER BY sessions DESC LIMIT 10"
        ).fetchall()

        if projects:
            for i, p in enumerate(projects, 1):
                print(f"     {i}. {p['project']} ({p['sessions']} sessions)", flush=True)
            print("     These were auto-detected from your JSONL files.", flush=True)
            from db import user_projects_path
            print(f"     Name your own projects in {user_projects_path()}", flush=True)
            print("     (run 'burnctl show-other' to see what is unnamed)", flush=True)
        else:
            print("     No sessions found yet.", flush=True)
            print("     Run 'python3 cli.py scan' after using Claude Code.", flush=True)

        # Question 3: Account name
        print(flush=True)
        print("  3. What should we call this account?", flush=True)
        print("     (e.g. 'Personal', 'Work', 'My Mac')", flush=True)
        try:
            name = input("     Account name: ").strip() or "Personal"
        except EOFError:
            name = "Personal"

    # Save to DB
    acct_row = conn.execute("SELECT account_id FROM accounts LIMIT 1").fetchone()
    if acct_row:
        conn.execute(
            "UPDATE accounts SET label=?, plan=?, monthly_cost_usd=?, "
            "window_token_limit=? WHERE account_id=?",
            (f"{name} ({plan.title()})", plan, cost, tokens, acct_row["account_id"]),
        )
        conn.commit()

        # Auto-discover Claude Code data paths and seed them so new users
        # don't inherit a hardcoded default that doesn't match their box.
        try:
            from scanner import discover_claude_paths
            discovered = discover_claude_paths()
            paths = [d["path"] for d in discovered if d.get("exists")]
            conn.execute(
                "UPDATE accounts SET data_paths=? WHERE account_id=?",
                (json.dumps(paths), acct_row["account_id"]),
            )
            conn.commit()
            print(flush=True)
            if paths:
                print(f"  Found {len(paths)} data path(s):", flush=True)
                for p in paths:
                    files = next((d.get("estimated_records", 0) for d in discovered if d["path"] == p), 0)
                    print(f"    - {p}  ({files} files)", flush=True)
            else:
                print("  No Claude Code data paths found yet.", flush=True)
                print("  Run Claude Code at least once, then re-run init.", flush=True)
        except Exception as e:
            print(f"  (auto-discover skipped: {e})", flush=True)

    # The wizard got to the end: the dashboard's first-run check reads this.
    set_setting(conn, SETUP_COMPLETED_KEY, "1")

    print(flush=True)
    print("  Dashboard configured!", flush=True)
    print(f"    Account: {name} ({plan.title()})", flush=True)
    print(f"    Plan cost: ${cost}/mo", flush=True)
    if tokens:
        print(f"    Window: {tokens:,} tokens per 5 hours", flush=True)
    print(flush=True)
    print("  Fix generator (optional): burnctl keys --set-provider", flush=True)
    print("  Skip this to use burnctl without LLM features.", flush=True)
    print(flush=True)
    print("  Starting dashboard...", flush=True)
    print(flush=True)
    conn.close()

    # Auto-start dashboard after init. skip_init: the wizard has just run, and
    # with no sessions scanned yet the first-run check would ask it all again.
    if start_dashboard:
        cmd_dashboard(skip_init=True)


def cmd_scan():
    # `scan --reprocess` re-tags every existing session row from source JSONL
    # without re-reading file offsets. It's the fix for "I added a new project
    # to config.py but my old sessions still say Other".
    if "--reprocess" in sys.argv:
        cmd_scan_reprocess()
        return
    init_db()
    rows = scan_all()
    conn = get_conn()
    n = generate_insights(conn)
    # Waste-pattern detection after every scan
    try:
        from waste_patterns import detect_all as _detect_waste
        waste_summary = _detect_waste(conn)
    except Exception as e:
        waste_summary = {"error": str(e)}
    conn.close()
    print(f"Scan complete: {rows} new rows (incremental), {n} insights generated")
    if isinstance(waste_summary, dict) and "error" not in waste_summary:
        parts = [f"{k}={v}" for k, v in waste_summary.items() if v]
        if parts:
            print(f"Waste patterns: {', '.join(parts)}")


def cmd_waste():
    """Run waste-pattern detection standalone and print a summary."""
    _connect_or_exit().close()  # no usable DB -> stop; init_db() would create one
    init_db()
    conn = get_conn()
    from waste_patterns import detect_all as _detect_waste
    summary = _detect_waste(conn)
    print()
    print("  Waste patterns detected (last scan)")
    print(f"  {'-' * 40}")
    for k, v in summary.items():
        print(f"  {k:<20} {v:>6}")
    print()
    rows = conn.execute(
        "SELECT project, pattern_type, COUNT(*) AS n, SUM(token_cost) AS cost "
        "FROM waste_events GROUP BY project, pattern_type ORDER BY cost DESC LIMIT 10"
    ).fetchall()
    if rows:
        print("  Top waste events by estimated cost:")
        print(f"  {'Project':<18} {'Pattern':<18} {'Count':>6} {'$Cost':>10}")
        print(f"  {'-' * 56}")
        for r in rows:
            print(f"  {str(r[0] or '-'):<18} {str(r[1] or '-'):<18} "
                  f"{(r[2] or 0):>6} ${(r[3] or 0):>9.2f}")
        print()
    conn.close()


def _fmt_fix_header(f):
    dt = datetime.fromtimestamp(f["created_at"], tz=timezone.utc).strftime("%b %d")
    return f"#{f['id']:<3} {f['project']} · {f['waste_pattern']} · {f['title']}  (applied {dt})"


def _fmt_status_badge(status):
    return {
        "applied": "measuring",
        "measuring": "measuring",
        "confirmed": "confirmed ✓",
        "reverted": "reverted",
    }.get(status, status)


def cmd_fixes():
    """List all recorded fixes with current status."""
    init_db()
    conn = get_conn()
    from fix_tracker import all_fixes_with_latest
    fixes = all_fixes_with_latest(conn)
    conn.close()

    print()
    if not fixes:
        print("  Fix Tracker — no fixes recorded yet")
        print()
        print("  Start by recording one:")
        print("    python3 cli.py fix add")
        print()
        return

    print(f"  Fix Tracker — {len(fixes)} fix{'es' if len(fixes) != 1 else ''} recorded")
    print(f"  {'─' * 60}")
    now = int(time.time())
    for f in fixes:
        baseline = f.get("baseline") or {}
        plan = baseline.get("plan_type", "max")
        days_elapsed = max(int((now - (f["created_at"] or now)) / 86400), 0)
        status_txt = _fmt_status_badge(f["status"])
        print(f"  #{f['id']:<3} {f['project']} · {f['waste_pattern']} · {f['title']}")
        print(f"       applied {datetime.fromtimestamp(f['created_at'], tz=timezone.utc).strftime('%b %d')} · "
              f"status: {status_txt} · {days_elapsed}d elapsed")

        latest = f.get("latest")
        if f["status"] == "confirmed" and latest:
            delta = latest.get("delta", {})
            waste = delta.get("waste_events", {})
            eff = delta.get("waste_free_ratio") or delta.get("effective_window_pct", {})
            cost = delta.get("avg_cost_per_session", {})
            wb = waste.get("before", 0); wa = waste.get("after", 0); wp = waste.get("pct_change", 0)
            if plan in ("max", "pro"):
                eb = eff.get("before", 0); ea = eff.get("after", 0)
                print(f"       before: {wb} → after: {wa} ({wp:+.0f}%) · window: {eb}% → {ea}%")
            else:
                cb = cost.get("before", 0); ca = cost.get("after", 0); cp = cost.get("pct_change", 0)
                print(f"       before: {wb} → after: {wa} ({wp:+.0f}%) · cost/sess: ${cb:.2f} → ${ca:.2f} ({cp:+.0f}%)")
        elif f["status"] in ("applied", "measuring"):
            waste_b = (baseline.get("waste_events") or {}).get("total", 0)
            print(f"       baseline: {waste_b} waste events · run: python3 cli.py measure {f['id']}")
        elif f["status"] == "reverted":
            print(f"       reverted")
        print()
    print(f"  {'─' * 60}")
    print()
    conn.close() if False else None  # conn already closed above; kept for pyflake silence


def cmd_fix_add():
    """Interactive baseline + fix recorder."""
    # This command prompts for input; without a terminal (piped stdin / CI /
    # a fresh-install probe) input() would EOFError and traceback. Fail cleanly
    # with guidance instead — same "clear message, never a stack trace" rule as
    # the DB guards.
    if not sys.stdin.isatty():
        print("  burnctl fix add needs an interactive terminal (it prompts for "
              "input).\n  Run it directly in a terminal, not piped or in CI.",
              file=sys.stderr)
        sys.exit(1)
    init_db()
    conn = get_conn()
    from fix_tracker import record_fix, WASTE_PATTERNS, FIX_TYPES, WASTE_PATTERN_LABELS

    # Discover candidate projects from the live DB
    project_rows = conn.execute(
        "SELECT project, COUNT(*) AS n FROM sessions GROUP BY project ORDER BY n DESC"
    ).fetchall()
    projects = [r[0] for r in project_rows if r[0]]

    print()
    print("  Record a fix — burnctl Fix Tracker")
    print(f"  {'─' * 50}")
    if projects:
        print("  Projects in the DB:")
        for i, p in enumerate(projects, 1):
            print(f"    {i}. {p}")
        print()
    project = input("  Project name: ").strip()
    if not project:
        print("  Cancelled.")
        return

    print()
    print("  What waste pattern did you fix?")
    for i, p in enumerate(WASTE_PATTERNS, 1):
        print(f"    {i}. {p} — {WASTE_PATTERN_LABELS.get(p, '')}")
    sel = input("  Number or name: ").strip()
    if sel.isdigit():
        idx = int(sel) - 1
        pattern = WASTE_PATTERNS[idx] if 0 <= idx < len(WASTE_PATTERNS) else "custom"
    else:
        pattern = sel if sel in WASTE_PATTERNS else "custom"

    title = input("  Fix title (one line): ").strip()
    if not title:
        title = f"{pattern} fix"

    print()
    print("  Fix type:")
    for i, t in enumerate(FIX_TYPES, 1):
        print(f"    {i}. {t}")
    sel = input("  Number or name: ").strip()
    if sel.isdigit():
        idx = int(sel) - 1
        fix_type = FIX_TYPES[idx] if 0 <= idx < len(FIX_TYPES) else "other"
    else:
        fix_type = sel if sel in FIX_TYPES else "other"

    print()
    print("  What exactly changed? (paste your fix, end with a blank line)")
    lines = []
    while True:
        try:
            line = input("    ")
        except EOFError:
            break
        if not line and (not lines or lines[-1] == ""):
            break
        lines.append(line)
    fix_detail = "\n".join(lines).strip()

    print()
    print(f"  Capturing baseline for {project}…")
    fix_id, baseline = record_fix(conn, project, pattern, title, fix_type, fix_detail)
    conn.close()

    waste_total = (baseline.get("waste_events") or {}).get("total", 0)
    eff = baseline.get("waste_free_ratio") or baseline.get("effective_window_pct", 0) or 0
    avg_cost = baseline.get("avg_cost_per_session", 0)
    print(f"  ✓ Baseline: {waste_total} waste events, "
          f"{eff:.0f}% waste-free ratio, ${avg_cost:.2f}/session API-equiv")
    print(f"  ✓ Fix #{fix_id} recorded.")
    print()
    print("  Next steps:")
    print("    1. Apply your fix to the project now.")
    print("    2. Use Claude Code normally for 7+ days.")
    print(f"    3. Run: python3 cli.py measure {fix_id}")
    print()


def cmd_fix_generate():
    """`burnctl fix generate <waste_event_id>` — v2-F4 Phase 1.

    Generates a CLAUDE.md rule proposal for one waste event via the
    Anthropic API, persists it as a `proposed` fix, and prints the
    human-readable proposal."""
    if len(sys.argv) < 4 or not sys.argv[3].isdigit():
        print("Usage: python3 cli.py fix generate <waste_event_id>")
        sys.exit(1)
    wid = int(sys.argv[3])
    init_db()
    conn = get_conn()
    from fix_generator import generate_fix, insert_generated_fix
    gen = generate_fix(wid, conn)
    if gen.get("error"):
        print()
        print(f"  Error: {gen['error']}")
        print()
        conn.close()
        sys.exit(1)

    fix_id = insert_generated_fix(conn, wid, gen)
    conn.close()

    print()
    print("=== FIX PROPOSAL ===")
    print(f"Pattern:  {gen['pattern_type']}")
    print(f"Project:  {gen['project']}")
    print(f"Risk:     {gen['risk_level']}")
    print(f"Impact:   ~{gen['expected_impact_pct']}% reduction expected")
    print()
    print("RULE (append to CLAUDE.md):")
    print("\u2500" * 26)
    print(gen["rule_text"])
    print("\u2500" * 26)
    print()
    print("REASONING:")
    print(gen["reasoning"])
    print()
    if gen.get("settings_change"):
        print("SETTINGS CHANGE:")
        print(json.dumps(gen["settings_change"], indent=2))
        print()
    if fix_id is not None:
        print(f"Fix saved with ID {fix_id} (status=proposed)")
    else:
        print("Fix could not be persisted to DB (see logs); rule is printed above.")
    print("To apply manually: copy rule above into your project CLAUDE.md")
    print("Phase 2 will add: burnctl fix apply {fix_id}".format(fix_id=fix_id))
    print()


def cmd_measure():
    """Capture current metrics for a fix and print a plan-aware verdict.

    With --auto, re-measures every fix in status='measuring' silently and
    prints a one-line summary. Designed for hooks or quick polls.
    """
    if len(sys.argv) >= 3 and sys.argv[2] == "--auto":
        from fix_tracker import auto_measure_pending
        s = auto_measure_pending()
        if s["measured"] == 0:
            print("No fixes currently measuring.")
            return
        print(
            f"Auto-measured {s['measured']} fix(es): "
            f"{s['improving']} improving, "
            f"{s['neutral']} neutral, "
            f"{s['worsened']} worsened, "
            f"{s['insufficient_data']} insufficient_data, "
            f"{s['errors']} errors"
        )
        return

    if len(sys.argv) < 3 or not sys.argv[2].isdigit():
        print("Usage: python3 cli.py measure <fix_id>")
        print("       python3 cli.py measure --auto   (re-measure all pending)")
        sys.exit(1)
    fix_id = int(sys.argv[2])
    init_db()
    conn = get_conn()
    from fix_tracker import measure_fix, build_share_card
    from db import get_fix, get_latest_fix_measurement
    delta, verdict, metrics = measure_fix(conn, fix_id)
    if delta is None:
        print(f"Fix #{fix_id} not found.")
        conn.close()
        sys.exit(1)

    fix = get_fix(conn, fix_id)
    plan = delta.get("plan_type", "max")
    plan_cost = delta.get("plan_cost_usd", 0)
    project = fix["project"]
    pattern = fix["waste_pattern"]
    title = fix["title"]

    waste = delta.get("waste_events", {})
    flounder = delta.get("floundering", {})
    reads = delta.get("repeated_reads", {})
    eff = delta.get("waste_free_ratio") or delta.get("effective_window_pct", {})
    fpw = delta.get("files_per_window", {})
    turns = delta.get("avg_turns_per_session", {})
    cps = delta.get("avg_cost_per_session", {})
    total_cost = delta.get("cost_usd", {})
    days = delta.get("days_elapsed", 0)
    sessions_since = delta.get("sessions_since_fix", 0)
    api_eq = delta.get("api_equivalent_savings_monthly", 0)
    multiplier = delta.get("improvement_multiplier", 1.0)

    def row(label, before, after, change, sign="pct", ok=None):
        change_str = f"{change:+.0f}%"
        marker = ""
        if ok is not None:
            marker = "  ✓" if ok else "  ✗"
        if sign == "money":
            return f"  {label:<22} ${before:<10.2f} ${after:<10.2f} {change_str}{marker}"
        if sign == "pct":
            return f"  {label:<22} {before!s:<11} {after!s:<11} {change_str}{marker}"
        return f"  {label:<22} {before!s:<11} {after!s:<11} {change_str}{marker}"

    print()
    print(f"  Measuring Fix #{fix_id}: {project} · {pattern} — {title}")
    print(f"  {'─' * 60}")
    print(f"  {'Metric':<22} {'Before':<11} {'After':<11} {'Change'}")
    print(f"  {'─' * 60}")
    print(row("Floundering events", flounder.get("before", 0), flounder.get("after", 0), flounder.get("pct_change", 0), ok=flounder.get("pct_change", 0) < 0))
    print(row("Repeated reads", reads.get("before", 0), reads.get("after", 0), reads.get("pct_change", 0), ok=reads.get("pct_change", 0) < 0))
    print(row("Waste total", waste.get("before", 0), waste.get("after", 0), waste.get("pct_change", 0), ok=waste.get("pct_change", 0) < 0))

    if plan in ("max", "pro"):
        print(row("Window efficiency", f"{eff.get('before', 0)}%", f"{eff.get('after', 0)}%",
                  eff.get("pct_change", 0), ok=eff.get("pct_change", 0) > 0))
        print(row("Files per window", fpw.get("before", 0), fpw.get("after", 0),
                  fpw.get("pct_change", 0), ok=fpw.get("pct_change", 0) > 0))
        print(row("Avg turns/session", turns.get("before", 0), turns.get("after", 0), turns.get("pct_change", 0)))
        print(row("API-equiv cost/sess", cps.get("before", 0), cps.get("after", 0),
                  cps.get("pct_change", 0), sign="money"))
    else:
        print(row("Cost per session", cps.get("before", 0), cps.get("after", 0),
                  cps.get("pct_change", 0), sign="money", ok=cps.get("pct_change", 0) < 0))
        print(row("Total cost (window)", total_cost.get("before", 0), total_cost.get("after", 0),
                  total_cost.get("pct_change", 0), sign="money", ok=total_cost.get("pct_change", 0) < 0))

    print(f"  {'─' * 60}")
    verdict_upper = verdict.replace("_", " ").upper()
    marker = "✓" if verdict == "improving" else ("✗" if verdict == "worsened" else "—")
    print(f"  Verdict: {verdict_upper} {marker}  ({days} days, {sessions_since} sessions)")
    print()
    if plan in ("max", "pro"):
        # UX-3: pattern-scoped honest framing. Project-wide ROI claim
        # removed — baseline is project-scoped, so dollar savings can't
        # be attributed to a single fix.
        pb = delta.get("pattern_before")
        pa = delta.get("pattern_after")
        pct = delta.get("pattern_pct_change")
        pb_s = "—" if pb is None else str(pb)
        pa_s = "—" if pa is None else str(pa)
        pct_s = "" if pct is None else f" ({pct}%)"
        print(f"  {pattern} (last 7d): {pb_s} → {pa_s}{pct_s}")
        print(f"  Plan: same ${plan_cost:.0f}/mo · project-level observation")
    else:
        print(f"  Monthly savings: ~${api_eq:.0f}/mo")
    print()

    latest = get_latest_fix_measurement(conn, fix_id)
    card = build_share_card(fix, latest)
    conn.close()
    print("  Share card:")
    print()
    for line in card.split("\n"):
        print("    " + line)
    print()


def cmd_mcp():
    """Print MCP server settings.json snippet + run a quick smoke test."""
    import subprocess as _sp
    mcp_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mcp_server.py")
    snippet = {
        "mcpServers": {
            "burnctl": {
                "command": "python3",
                "args": [mcp_path],
            }
        }
    }
    print()
    print("  burnctl MCP server")
    print(f"  {'-' * 50}")
    print("  Add this to ~/.claude/settings.json (merge with any existing")
    print("  `mcpServers` block — don't overwrite the whole file):")
    print()
    print(json.dumps(snippet, indent=2))
    print()
    print("  Running smoke test…")
    print()
    # The smoke test exercises every tool against the DB, so validate the DB
    # HERE, in-process, before spawning anything. Two reasons: the child's
    # init_db() would raise and the parent would reprint its traceback as its
    # own output, and the parent's exit status would stay 0 while the message
    # said the DB was unreadable. An absent DB is not a failure -- init_db()
    # creates it -- so only an existing-but-unusable file is reported, by
    # main()'s single handler.
    from db import connect_existing, resolved_db_path
    _db = resolved_db_path()
    if _db is not None:
        connect_existing(_db).close()
    try:
        result = _sp.run(["python3", mcp_path, "test"], capture_output=True, text=True, timeout=15)
        print("  " + (result.stdout.strip() or "(no output)"))
        if result.stderr.strip():
            print("  stderr: " + result.stderr.strip())
        if result.returncode != 0:
            print(f"  exit code: {result.returncode}")
    except Exception as e:
        print(f"  FAILED to run mcp_server.py test: {e}")
    print()


def _read_session_id_from_jsonl(filepath):
    """Return the first sessionId/session_id/uuid found in a JSONL file, or
    None. Only reads until it finds one — cheap even for huge files."""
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


def cmd_scan_reprocess():
    """Re-tag every tracked session using the current project map: the
    built-in one with the user's ~/.burnctl/projects.json merged over it
    (db.get_project_map_config).

    Steps:
      1. Sync config.PROJECT_MAP → account_projects (so keyword edits land).
      2. Walk scan_state.file_path (the authoritative list of scanned files).
      3. For each file, read the first sessionId and resolve project/account
         from the file's folder path.
      4. UPDATE sessions SET source_path, project, account WHERE session_id.
      5. Print a before/after distribution diff.
    """
    import json as _json  # local alias so we don't shadow module-level imports
    from scanner import resolve_project, _parse_subagent_info
    init_db()
    conn = get_conn()

    # Snapshot before
    before = dict(conn.execute(
        "SELECT project, COUNT(*) FROM sessions GROUP BY project"
    ).fetchall())
    total_before = sum(before.values())

    # Step 1 — sync keyword map from config.py
    sync_project_map_from_config(conn)
    project_map = get_project_map_config(conn)

    # Step 2 — list all tracked JSONL files
    files = [r[0] for r in conn.execute(
        "SELECT file_path FROM scan_state ORDER BY file_path"
    ).fetchall()]

    updated = 0
    skipped_missing = 0
    skipped_no_sid = 0
    resolved_counts = {}

    for filepath in files:
        if not os.path.isfile(filepath):
            skipped_missing += 1
            continue
        sid = _read_session_id_from_jsonl(filepath)
        if not sid:
            skipped_no_sid += 1
            continue
        # Subagent files inherit the parent's project tag — resolve against
        # the parent project folder (grandparent of `subagents/`) when this
        # is a subagent file.
        is_subagent, parent_sid = _parse_subagent_info(filepath)
        if is_subagent:
            parent_project_folder = filepath.split("/subagents/")[0]
            parent_project_folder = os.path.dirname(parent_project_folder)
            folder = parent_project_folder or os.path.dirname(filepath)
        else:
            folder = os.path.dirname(filepath)
        project, account = resolve_project(folder, project_map)
        cur = conn.execute(
            "UPDATE sessions SET source_path = ?, project = ?, account = ?, "
            "                     is_subagent = ?, parent_session_id = ? "
            "WHERE session_id = ? AND source_path = ?",
            (filepath, project, account, is_subagent, parent_sid, sid, filepath)
        )
        updated += cur.rowcount
        resolved_counts[project] = resolved_counts.get(project, 0) + 1

    conn.commit()

    # Snapshot after
    after = dict(conn.execute(
        "SELECT project, COUNT(*) FROM sessions GROUP BY project"
    ).fetchall())
    total_after = sum(after.values())

    print()
    print(f"  Reprocessed: {updated:,} session rows across {len(files):,} files")
    print(f"  Files skipped (missing on disk): {skipped_missing}")
    print(f"  Files skipped (no sessionId):    {skipped_no_sid}")
    print()
    print(f"  {'Project':<22} {'Before':>8} {'After':>8} {'Delta':>8}")
    print(f"  {'-' * 50}")
    all_projs = sorted(set(before.keys()) | set(after.keys()),
                       key=lambda p: -(after.get(p, 0) or 0))
    for p in all_projs:
        b = before.get(p, 0)
        a = after.get(p, 0)
        d = a - b
        delta = f"{d:+,}" if d else "—"
        print(f"  {str(p):<22} {b:>8,} {a:>8,} {delta:>8}")
    print(f"  {'-' * 50}")
    print(f"  {'TOTAL':<22} {total_before:>8,} {total_after:>8,}")
    print()

    conn.close()


def cmd_show_other():
    """List every source path currently tagged 'Other' so the user can see
    what keywords need adding to ~/.burnctl/projects.json."""
    init_db()
    conn = get_conn()
    rows = conn.execute(
        "SELECT source_path, COUNT(*) AS n, COUNT(DISTINCT session_id) AS sessions "
        "FROM sessions WHERE project = 'Other' "
        "GROUP BY source_path ORDER BY n DESC"
    ).fetchall()
    conn.close()

    if not rows:
        print("\n  No sessions are tagged 'Other'. Every session has a project.\n")
        return

    print(f"\n  Sessions tagged 'Other' — {len(rows)} distinct source paths:")
    print(f"  {'-' * 72}")
    for r in rows:
        path = r[0] or "(empty)"
        n = r[1]
        s = r[2]
        # Truncate long paths for readability
        display = path if len(path) <= 60 else "…" + path[-59:]
        print(f"  {display:<62} {n:>5} rows / {s:>3} sessions")
    print(f"  {'-' * 72}")
    from db import user_projects_path
    path = user_projects_path()
    state = "exists" if os.path.isfile(path) else "does not exist yet"
    print("  To name these, map a keyword from each folder path to a project")
    print(f"  name in {path} ({state}):")
    print('    {"myproject": "MyProject", "client-a": "ClientWork"}')
    print("  then run:")
    print("    burnctl scan --reprocess")
    print()


# Minimum width of the cost column, matching the "Cost 30d" header. It is a
# floor, not a cap: the real width is measured from the values actually being
# printed (see _cost_cell_width), because any fixed width eventually goes
# ragged. Two earlier attempts at this were both wrong, in the same way --
# "$%8.2f" and "$%7.2f?" differ in pad digits, so they match only below
# $10,000; padding to a constant 10 only moves the break to $100,000. Each time
# the test pinned a value too small to show it.
_COST_CELL_W = 10


def _cost_cell_width(cells):
    """The width every cost cell shares: the widest one, or the header."""
    return max([_COST_CELL_W] + [len(c) for c in cells])


def _fmt_cost_30d(p, width=_COST_CELL_W):
    """The cost cell for one project row, right-aligned in `width`.

    A project whose requests could not be priced must not read "$0.00". That is
    the same "unknown counted as zero" the scanner stopped doing, reappearing at
    the presentation layer, and it is worse here because it is what a human
    actually reads. Three cases:

      no unpriced rows      -> "$    1.23"
      some, plus real cost  -> "$   1.23?"  partial total, '?' says so
      all unpriced          -> "  unknown"

    The TOTAL row goes through this function too. It used to build its own cell
    inline, which is why an all-unpriced account printed a project cell reading
    "unknown" and, one line below it, a TOTAL reading "$0.00" -- the same
    unknown-as-zero defect, in the row a reader is most likely to take away.
    """
    unpriced = p.get("unpriced_rows", 0)
    cost = p["cost_usd_30d"]
    if unpriced and not cost:
        cell = "unknown"
    elif unpriced:
        cell = f"${cost:.2f}?"
    else:
        cell = f"${cost:.2f}"
    return cell.rjust(width)


def cmd_stats():
    """`burnctl stats` — per-project table for the last 30 days. A READ.

    It used to call scan_all() first, so the command most people reach for
    while a scan is already running wrote the DB and reported "[scanner]
    Scanned N files". It now reads what is there and says when that data was
    collected, leaving ingestion to `burnctl scan`.
    """
    conn = _connect_or_exit()
    _print_last_scan_line(conn)
    ACCOUNTS = get_accounts_config(conn)

    print()
    for acct_key, acct_info in ACCOUNTS.items():
        am = account_metrics(conn, acct_key)
        projs = project_metrics(conn, acct_key)

        label = acct_info["label"]
        plan = acct_info.get("plan", "max").upper()
        cost = acct_info.get("monthly_cost_usd", 0)
        roi = am.get("subscription_roi", 0)
        # Every dollar figure below is computed from the priced rows only. When
        # some rows could not be priced, each one has to say so where it is
        # read -- a footnote under the table does not reach someone who stops
        # at the ROI on the first line.
        unpriced_n = am.get("unpriced_rows_30d", 0)
        partial = " (partial)" if unpriced_n else ""

        print(f"  {label} ({plan} ${cost}/mo) — ROI: {roi}x{partial}")
        # One width for the header, every row and the TOTAL, measured from the
        # values about to be printed.
        total_as_row = {"cost_usd_30d": am["total_cost_30d"],
                        "unpriced_rows": unpriced_n}
        cost_w = _cost_cell_width(
            [_fmt_cost_30d(p) for p in projs] + [_fmt_cost_30d(total_as_row)])

        print(f"  {'Project':<15} {'Tokens':>12} {'Cost 30d':>{cost_w}} {'Cache%':>8} {'Model':<14} {'Sessions':>8}")
        print(f"  {'-' * 73}")

        for p in projs:
            model_short = p["dominant_model"].replace("claude-", "")
            print(
                f"  {p['name']:<15} {p['total_tokens']:>12,} "
                f"{_fmt_cost_30d(p, cost_w)} {p['cache_hit_rate']:>7.1f}% "
                f"{model_short:<14} {p['session_count']:>8}"
            )

        print(f"  {'-' * 73}")
        print(f"  {'TOTAL':<15} {'':>12} "
              f"{_fmt_cost_30d(total_as_row, cost_w)} {am['cache_hit_rate']:>7.1f}%")
        # Cache ROI is computed from priced rows only, so it carries the same
        # marker as the dollars above it.
        print(f"  Sessions today: {am['sessions_today']}  |  "
              f"Cache ROI: ${am['cache_roi_usd']:.2f}{partial}")
        # A total that silently omits rows is not an honest total. These are
        # requests whose model is not in pricing.py, so no figure exists for
        # them -- they are NOT zero, and they are not folded into the dollars
        # above. Their tokens ARE counted in the Tokens column.
        unpriced = unpriced_n
        if unpriced:
            affected = sorted(p["name"] for p in projs if p.get("unpriced_rows"))
            print(f"  Cost unknown: {unpriced} request(s) could not be priced "
                  f"(model not in pricing.py) — excluded from the total above, "
                  f"not counted as $0")
            if affected:
                print(f"                affected: {', '.join(affected)}")
        print()

    # Efficiency score (across all accounts)
    try:
        eff = compute_efficiency_score(conn)
        print(f"  Efficiency Score: {eff['score']}/100 (Grade {eff['grade']})")
        print(f"  Top improvement: {eff['top_improvement']}")
        print()
    except Exception:
        pass

    print("  Run `python3 cli.py keys` to retrieve the dashboard_key (never printed here).")
    print()

    conn.close()


def cmd_insights():
    init_db()
    conn = get_conn()
    generate_insights(conn)

    insights = get_insights(conn, dismissed=0)
    conn.close()

    if not insights:
        print("No active insights.")
        return

    print(f"\n  Active Insights ({len(insights)})")
    print(f"  {'=' * 70}")

    colors = {
        "model_waste": "AMBER", "cache_spike": "RED", "compaction_gap": "AMBER",
        "cost_target": "GREEN", "window_risk": "RED", "roi_milestone": "GREEN",
        "heavy_day": "BLUE", "best_window": "BLUE",
    }

    for i in insights:
        itype = i["insight_type"]
        color = colors.get(itype, "INFO")
        dt = datetime.fromtimestamp(i["created_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        print(f"  [{color:>5}] {dt}  {i['message']}")

    print()


def cmd_window():
    init_db()
    conn = get_conn()
    ACCOUNTS = get_accounts_config(conn)

    print()
    for acct_key, acct_info in ACCOUNTS.items():
        wm = window_intelligence(conn, acct_key)
        label = acct_info["label"]
        limit = acct_info.get("window_token_limit", 1_000_000)

        ws = datetime.fromtimestamp(wm["window_start"], tz=timezone.utc).strftime("%H:%M UTC")
        we = datetime.fromtimestamp(wm["window_end"], tz=timezone.utc).strftime("%H:%M UTC")

        pct = wm["window_pct"]
        status = "OK"
        if pct > 80:
            status = "DANGER"
        elif pct > 50:
            status = "CAUTION"

        print(f"  {label}")
        print(f"  Window: {ws} - {we}")
        print(f"  Used: {wm['total_tokens']:,} / {limit:,} ({pct:.1f}%) [{status}]")

        if wm["minutes_to_limit"]:
            print(f"  Predicted exhaust: ~{wm['minutes_to_limit']} min")
        if wm.get("burn_per_minute", 0) > 0:
            print(f"  Burn rate: {int(wm['burn_per_minute']):,} tok/min")

        safe = "Yes" if wm.get("safe_for_heavy_session") else "No"
        print(f"  Safe for heavy session: {safe}")
        print(f"  Best start hour (UTC): {wm.get('best_start_hour', '?')}:00")

        history = wm.get("window_history", [])
        if history:
            avg = sum(w.get("pct_used", 0) for w in history) / len(history)
            print(f"  Last {len(history)} windows avg: {avg:.1f}%")

        print()

    conn.close()


def cmd_export():
    init_db()
    conn = get_conn()
    since = int((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())
    rows = conn.execute(
        "SELECT * FROM sessions WHERE timestamp >= ? ORDER BY timestamp", (since,)
    ).fetchall()
    conn.close()

    outpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "usage_export.csv")
    with open(outpath, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "session_id", "timestamp", "datetime", "project", "account", "model",
            "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
            "cost_usd", "source_path", "compaction_detected",
        ])
        for r in rows:
            dt = datetime.fromtimestamp(r["timestamp"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            writer.writerow([
                r["session_id"], r["timestamp"], dt, r["project"], r["account"], r["model"],
                r["input_tokens"], r["output_tokens"], r["cache_read_tokens"], r["cache_creation_tokens"],
                r["cost_usd"], r["source_path"], r["compaction_detected"],
            ])

    print(f"Exported {len(rows)} rows to {outpath}")


def cmd_realstory():
    """Print verified facts for a project. No estimates; empty = empty."""
    project = None
    for i, arg in enumerate(sys.argv):
        if arg == "--project" and i + 1 < len(sys.argv):
            project = sys.argv[i + 1]
            break
    if not project:
        print("Usage: python3 cli.py realstory --project <name>")
        sys.exit(1)

    from db import cost_text
    from fix_tracker import all_fixes_with_latest
    init_db()
    conn = get_conn()
    since = int((datetime.now(timezone.utc) - timedelta(days=30)).timestamp())

    # Session-level aggregation (rolls per-turn rows into sessions)
    totals = conn.execute(
        "WITH s AS ("
        "  SELECT session_id, SUM(cost_usd) AS cost, COUNT(*) AS turns, "
        "         SUM(output_tokens) AS out_tok, SUM(input_tokens) AS in_tok, "
        "         SUM(cache_read_tokens) AS cr, SUM(cache_creation_tokens) AS cw, "
        "         MIN(timestamp) AS ts, SUM(cost_usd IS NULL) AS unpriced "
        "  FROM sessions WHERE project = ? AND timestamp >= ? "
        "  GROUP BY session_id"
        ") "
        "SELECT COUNT(*) AS sessions, SUM(cost) AS total_cost, "
        "       AVG(cost) AS avg_cost, MAX(cost) AS max_cost, "
        "       AVG(out_tok) AS avg_out, "
        "       SUM(CASE WHEN cw=0 AND turns>10 THEN 1 ELSE 0 END) AS zero_cache, "
        "       SUM(in_tok) AS in_tok, SUM(cr) AS cr, "
        "       SUM(turns) AS requests, SUM(unpriced) AS unpriced "
        "FROM s",
        (project, since),
    ).fetchone()

    max_session = conn.execute(
        "WITH s AS ("
        "  SELECT session_id, SUM(cost_usd) AS cost, MIN(timestamp) AS ts, "
        "         SUM(cost_usd IS NULL) AS unpriced "
        "  FROM sessions WHERE project = ? GROUP BY session_id "
        # Any session of unknown cost might be the real maximum.
        ") SELECT session_id, cost, (SELECT SUM(unpriced) FROM s) AS unpriced, "
        "         datetime(ts,'unixepoch') AS date "
        "FROM s ORDER BY cost DESC LIMIT 1",
        (project,),
    ).fetchone()

    waste_rows = conn.execute(
        # Waste is stored as 0 when its session has no known cost, so ask the
        # session rows whether that 0 is real.
        "SELECT pattern_type, COUNT(*) AS n, SUM(token_cost) AS cost, "
        "       SUM(token_cost IS NULL OR EXISTS ("
        "         SELECT 1 FROM sessions s WHERE s.session_id = w.session_id "
        "         AND s.cost_usd IS NULL)) AS unpriced "
        "FROM waste_events w WHERE project=? AND detected_at >= ? "
        "GROUP BY pattern_type ORDER BY n DESC",
        (project, since),
    ).fetchall()

    compliance_rows = conn.execute(
        "SELECT pattern_id, status, COUNT(*) AS n "
        "FROM compliance_events WHERE project=? "
        "GROUP BY pattern_id, status ORDER BY pattern_id, status",
        (project,),
    ).fetchall()

    fix_rows = conn.execute(
        "SELECT f.id, f.title, f.waste_pattern, f.status, "
        "       (SELECT verdict FROM fix_measurements WHERE fix_id=f.id "
        "        ORDER BY measured_at DESC LIMIT 1) AS latest_verdict "
        "FROM fixes f WHERE project=? ORDER BY f.created_at DESC",
        (project,),
    ).fetchall()
    # Status and verdict as Fix Tracker reports them: it withdraws stored
    # results that compared an unknown cost.
    checked = {f["id"]: f for f in all_fixes_with_latest(conn)} if fix_rows else {}
    conn.close()

    sessions = (totals["sessions"] if totals else 0) or 0
    if sessions == 0:
        print(f"\n  REAL STORY — {project} (last 30 days)")
        print("  " + "=" * 60)
        print(f"  No sessions found for project '{project}'.")
        print("  (Run `python3 cli.py scan` if you expected data.)")
        return

    total_cost = totals["total_cost"] or 0
    avg_cost = totals["avg_cost"] or 0
    max_cost = totals["max_cost"] or 0
    avg_out = totals["avg_out"] or 0
    zero_cache = totals["zero_cache"] or 0
    in_tok = totals["in_tok"] or 0
    cr = totals["cr"] or 0
    cache_hit = cr / max(cr + in_tok, 1) * 100

    print(f"\n  REAL STORY — {project} (last 30 days)")
    print("  " + "=" * 60)
    print(f"  Sessions:          {sessions}")
    unpriced = totals["unpriced"] or 0
    print(f"  Total API-equiv:   {cost_text(total_cost, unpriced)}")
    print(f"  Avg per session:   {cost_text(avg_cost, unpriced)}")
    if max_session:
        print(f"  Max single session: {cost_text(max_session['cost'], max_session['unpriced'])} on {max_session['date']}")
    else:
        print(f"  Max single session: {cost_text(max_cost, unpriced)}")
    if unpriced:
        print(f"  Cost unknown: {unpriced} of {totals['requests']} request(s) could not be "
              f"priced — not counted as $0")

    print("\n  WASTE DETECTED:")
    if waste_rows:
        for r in waste_rows:
            print(f"    {r['pattern_type']:18} {r['n']:4} events  {cost_text(r['cost'], r['unpriced'])}")
    else:
        print("    (no waste events in last 30 days)")

    print("\n  CACHE:")
    print(f"    Sessions with ZERO cache + turns>10: {zero_cache} of {sessions}")
    print(f"    Cache hit rate (read/(read+input)):  {cache_hit:.1f}%")

    print("\n  MODEL FIT:")
    print(f"    Avg output tokens/session: {avg_out:,.0f} (Opus threshold: 500+ to justify)")

    print("\n  COMPLIANCE:")
    if compliance_rows:
        by_pat = {}
        for r in compliance_rows:
            by_pat.setdefault(r["pattern_id"], {})[r["status"]] = r["n"]
        for pat, stats in by_pat.items():
            v = stats.get("violated", 0)
            p = stats.get("passed", 0)
            total = v + p
            score = (p / total * 100) if total else 0
            print(f"    {pat:22} {score:5.1f}% pass ({v} violated / {p} passed)")
    else:
        print("    (no compliance events — run backfill)")

    print("\n  FIXES APPLIED:")
    if fix_rows:
        for r in fix_rows:
            fix = checked[r["id"]]
            verdict = (fix["latest"] or {}).get("verdict") or "unmeasured"
            title = (r["title"] or "")[:50]
            print(f"    #{r['id']:3} [{fix['status']:9}] {r['waste_pattern']:18} verdict:{verdict:18} {title}")
    else:
        print("    (no fixes yet)")
    print()


def _default_backup_dir():
    """Default backup directory: ``~/.burnctl/backups``.

    Resolution order:
      1. ``--output DIR`` on the CLI
      2. ``BURNCTL_BACKUP_DIR`` env var
      3. ``CLAUDASH_BACKUP_DIR`` env var (still honoured for upgraders)
      4. ``~/.burnctl/backups``

    The default used to be a hardcoded ``/root/backups/<brand>`` so that an
    existing rclone offsite sync kept picking the files up. That is wrong for
    everyone who is not the maintainer: no non-root user can write there, and
    the path was printed on every run. An operator who wants the files inside
    an rclone-swept tree sets ``BURNCTL_BACKUP_DIR`` instead -- host layout is
    host configuration, not a shipped constant.

    Upgraders: if your offsite sync watches a specific directory, set
    ``BURNCTL_BACKUP_DIR`` to it before the next backup, or the files will land
    in ``~/.burnctl/backups`` and your sync will quietly copy nothing new.
    """
    override = os.environ.get("BURNCTL_BACKUP_DIR") or os.environ.get("CLAUDASH_BACKUP_DIR")
    if override:
        return os.path.expanduser(override)
    return os.path.expanduser(os.path.join("~", ".burnctl", "backups"))


def _backup_filename(now=None):
    """burnctl-YYYYMMDD_HH.db — hourly precision."""
    now = now or datetime.now(timezone.utc)
    return f"burnctl-{now.strftime('%Y%m%d_%H')}.db"


def _prune_backups(backup_dir, keep_hourly=24, keep_daily=7):
    """Keep the most recent N hourly backups plus one backup per calendar day
    for the last M days. Delete the rest. Returns (kept_count, deleted_count).

    Filename shape: burnctl-YYYYMMDD_HH.db (also matches *.json sidecars).
    Legacy claudash-YYYYMMDD_HH.db files from before the rebrand are also
    pruned by the same rules.
    """
    import re as _re
    pat = _re.compile(r"^(?:burnctl|claudash)-(\d{8})_(\d{2})\.db$")
    files = []
    for fname in os.listdir(backup_dir):
        m = pat.match(fname)
        if m:
            date_str, hour_str = m.group(1), m.group(2)
            full = os.path.join(backup_dir, fname)
            files.append({
                "path": full, "name": fname,
                "date": date_str, "hour": hour_str,
                "mtime": os.path.getmtime(full),
            })
    files.sort(key=lambda x: x["mtime"], reverse=True)  # newest first

    keep_paths = set()

    # Hourly: newest N
    for f in files[:keep_hourly]:
        keep_paths.add(f["path"])

    # Daily: newest file per date, for the most recent M distinct dates
    seen_dates = []
    by_date = {}
    for f in files:  # already sorted newest-first
        if f["date"] not in by_date:
            by_date[f["date"]] = f["path"]
            seen_dates.append(f["date"])
        if len(seen_dates) >= keep_daily:
            break
    for p in by_date.values():
        keep_paths.add(p)

    # Delete everything else + their .json sidecars
    deleted = 0
    for f in files:
        if f["path"] in keep_paths:
            continue
        try:
            os.unlink(f["path"])
            sidecar = f["path"].replace(".db", ".json")
            if os.path.exists(sidecar):
                os.unlink(sidecar)
            deleted += 1
        except OSError:
            pass

    return len(keep_paths), deleted


def cmd_backup():
    """Hot sqlite3 backup + JSON export of fixes/fix_measurements.

    Usage: python3 cli.py backup [--output DIR] [--quiet]
    """
    quiet = "--quiet" in sys.argv
    out_dir = _default_backup_dir()
    if "--output" in sys.argv:
        i = sys.argv.index("--output")
        if i + 1 < len(sys.argv):
            out_dir = os.path.expanduser(sys.argv[i + 1])

    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        print(f"backup failed: cannot create {out_dir}: {e}", file=sys.stderr)
        sys.exit(1)

    from db import DB_PATH, get_conn
    if not os.path.exists(DB_PATH):
        print(f"backup failed: source DB missing at {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    now = datetime.now(timezone.utc)
    db_name = _backup_filename(now)
    db_path = os.path.join(out_dir, db_name)
    json_path = db_path.replace(".db", ".json")

    try:
        # 1. Hot copy via sqlite3 backup API (safe with WAL + live readers)
        src = get_conn()
        dst = __import__("sqlite3").connect(db_path)
        try:
            with dst:
                src.backup(dst)
        finally:
            dst.close()
            src.close()

        # 2. JSON export of fixes + fix_measurements
        export_conn = __import__("sqlite3").connect(DB_PATH, timeout=30)
        export_conn.row_factory = __import__("sqlite3").Row
        fixes = [dict(r) for r in export_conn.execute("SELECT * FROM fixes").fetchall()]
        meas = [dict(r) for r in export_conn.execute(
            "SELECT * FROM fix_measurements").fetchall()]
        export_conn.close()

        with open(json_path, "w") as f:
            json.dump({
                "exported_at": now.isoformat(),
                "fixes": fixes,
                "fix_measurements": meas,
            }, f, indent=2, default=str)

        # 3. Prune old backups
        kept, deleted = _prune_backups(out_dir, keep_hourly=24, keep_daily=7)
    except UnusableDatabase:
        raise  # one shared wording, printed by main()'s handler
    except Exception as e:
        print(f"backup failed: {e}", file=sys.stderr)
        sys.exit(1)

    db_size = os.path.getsize(db_path) / (1024 * 1024)
    if not quiet:
        print(f"burnctl backup — {now.strftime('%Y-%m-%d %H:%M UTC')}")
        print(f"  DB:         {db_path}  ({db_size:.2f} MB)")
        print(f"  JSON:       {json_path}  "
              f"(fixes={len(fixes)}, measurements={len(meas)})")
        print(f"  Retention:  {kept} backups kept, {deleted} pruned")
    sys.exit(0)


def cmd_restore():
    """Restore from a backup file.

    Usage: python3 cli.py restore --file PATH
    """
    src_path = None
    if "--file" in sys.argv:
        i = sys.argv.index("--file")
        if i + 1 < len(sys.argv):
            src_path = os.path.expanduser(sys.argv[i + 1])
    if not src_path:
        print("Usage: python3 cli.py restore --file PATH", file=sys.stderr)
        sys.exit(1)
    if not os.path.isfile(src_path):
        print(f"restore failed: file not found: {src_path}", file=sys.stderr)
        sys.exit(1)

    from db import DB_PATH

    # 1. Stop running dashboard if any
    restarted_pid = None
    if os.path.exists(_PIDFILE):
        try:
            with open(_PIDFILE) as f:
                existing_pid = int(f.read().strip() or "0")
            if existing_pid > 0:
                try:
                    os.kill(existing_pid, 15)  # SIGTERM
                    restarted_pid = existing_pid
                    print(f"Stopped dashboard pid {existing_pid}")
                    # Wait up to 10s for graceful shutdown
                    for _ in range(20):
                        try:
                            os.kill(existing_pid, 0)
                            time.sleep(0.5)
                        except ProcessLookupError:
                            break
                except (ProcessLookupError, PermissionError):
                    pass
        except (ValueError, OSError):
            pass

    # 2. Defensive backup of current DB before overwriting
    if os.path.exists(DB_PATH):
        safety = DB_PATH + ".pre-restore." + datetime.now(timezone.utc).strftime(
            "%Y%m%d_%H%M%S")
        try:
            import shutil
            shutil.copy2(DB_PATH, safety)
            print(f"Safety copy: {safety}")
        except Exception as e:
            print(f"restore failed: could not create safety copy: {e}",
                  file=sys.stderr)
            sys.exit(1)

    # 3. Copy backup → DB_PATH
    try:
        import shutil
        shutil.copy2(src_path, DB_PATH)
        # Remove WAL/SHM sidecars from the old DB — they refer to a
        # different content identity now.
        for suffix in ("-wal", "-shm"):
            p = DB_PATH + suffix
            if os.path.exists(p):
                os.unlink(p)
    except Exception as e:
        print(f"restore failed: copy error: {e}", file=sys.stderr)
        sys.exit(1)

    # 4. Integrity check
    try:
        chk = __import__("sqlite3").connect(DB_PATH, timeout=30)
        result = chk.execute("PRAGMA integrity_check").fetchone()[0]
        chk.close()
        if result != "ok":
            print(f"restore failed: integrity_check returned '{result}'",
                  file=sys.stderr)
            sys.exit(1)
        print(f"Integrity check: {result}")
    except Exception as e:
        print(f"restore failed: integrity_check error: {e}", file=sys.stderr)
        sys.exit(1)

    # 5. Row counts from restored DB
    try:
        rc = __import__("sqlite3").connect(DB_PATH, timeout=30)
        for table in ("sessions", "fixes", "fix_measurements",
                      "insights", "waste_events", "lifecycle_events",
                      "compliance_events"):
            try:
                n = rc.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                print(f"  {table}: {n}")
            except Exception:
                print(f"  {table}: (missing or error)")
        rc.close()
    except Exception as e:
        print(f"row-count inspection failed: {e}", file=sys.stderr)

    # 6. Relaunch dashboard if we stopped it
    if restarted_pid is not None:
        import subprocess
        log_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "server.log")
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__),
             "dashboard", "--no-browser", "--skip-init"],
            stdout=open(log_path, "a"),
            stderr=__import__("subprocess").STDOUT,
            start_new_session=True,
        )
        print("Dashboard restarted (detached)")

    print("Restore complete.")
    sys.exit(0)


def _prompt_secret(label):
    """Prompt for a secret without echoing. Falls back to visible input
    when no TTY (e.g. piped stdin). Returns stripped string or ''."""
    try:
        import getpass
        return (getpass.getpass(label) or "").strip()
    except (ImportError, EOFError, OSError):
        try:
            return (input(label) or "").strip()
        except EOFError:
            return ""


def _prompt_line(label, default=""):
    """Visible input, returns stripped string. Empty input returns default."""
    try:
        raw = input(label)
    except EOFError:
        raw = ""
    raw = (raw or "").strip()
    return raw if raw else default


def _setup_fix_provider(force_anthropic=False):
    """Interactive provider-setup wizard used by `keys --set-provider`
    (and, for backwards compat, `keys --set-anthropic` which hops straight
    to choice 1)."""
    init_db()
    from fix_generator import SUPPORTED_PROVIDERS
    conn = get_conn()

    if force_anthropic:
        choice = "1"
    else:
        print()
        print("  burnctl Fix Generator \u2014 Provider Setup")
        print("  " + "\u2500" * 40)
        print("  burnctl uses Claude to fix Claude Code waste.")
        print("  All providers below run Anthropic models only.")
        print()
        print("  [1] Anthropic API direct    ~$0.006/fix  console.anthropic.com")
        print("  [2] AWS Bedrock (Anthropic) ~$0.007/fix  requires ~/.aws/credentials")
        print("  [3] OpenRouter (Anthropic)  ~$0.008/fix  free credits at openrouter.ai")
        print("  [4] Skip \u2014 I'll set this up later")
        print()
        try:
            choice = (input("  Enter choice [1-4]: ") or "").strip()
        except EOFError:
            choice = "4"

    if choice == "1":
        key = _prompt_secret("  Enter Anthropic API key (starts with sk-ant-): ")
        if not key.startswith("sk-ant-") or len(key) <= 20:
            print("  Invalid key format. Must start with sk-ant-")
            conn.close()
            sys.exit(1)
        set_setting(conn, "fix_provider", "anthropic")
        set_setting(conn, "anthropic_api_key", key)
        info = SUPPORTED_PROVIDERS["anthropic"]
        print()
        print(f"  Provider saved: {info['label']}")
        print(f"  Cost: {info['cost_per_fix']} per fix")
        print("  Test with: burnctl fix generate <waste_event_id>")
        print()

    elif choice == "2":
        region = _prompt_line("  AWS region [us-east-1]: ", default="us-east-1")
        # Quick boto3 import check so the user knows before they try.
        try:
            import boto3  # noqa: F401
            boto3_ok = True
        except ImportError:
            boto3_ok = False
        set_setting(conn, "fix_provider", "bedrock")
        set_setting(conn, "aws_region", region)
        info = SUPPORTED_PROVIDERS["bedrock"]
        print()
        print(f"  Provider saved: {info['label']} (region: {region})")
        print(f"  Cost: {info['cost_per_fix']} per fix")
        if not boto3_ok:
            print("  NOTE: boto3 is not installed. Install with: pip install boto3")
        print("  Test with: burnctl fix generate <waste_event_id>")
        print()

    elif choice == "3":
        api_key = _prompt_secret("  Enter OpenRouter API key (starts with sk-or-): ")
        if not api_key:
            print("  API key is required. Cancelled.")
            conn.close()
            sys.exit(1)
        info = SUPPORTED_PROVIDERS["openrouter"]
        model = _prompt_line(
            f"  Model name [{info['default_model']}]: ",
            default=info["default_model"],
        )
        set_setting(conn, "fix_provider", "openrouter")
        set_setting(conn, "openrouter_api_key", api_key)
        set_setting(conn, "openrouter_model", model)
        print()
        print(f"  Provider saved: {info['label']}")
        print(f"  Model: {model}")
        print(f"  Cost: {info['cost_per_fix']} per fix")
        print("  Test with: burnctl fix generate <waste_event_id>")
        print()

    elif choice == "4":
        set_setting(conn, "fix_provider", "")
        print()
        print("  Skipped. Run `burnctl keys --set-provider` when ready.")
        print("  (burnctl will continue to work without fix generation.)")
        print()
    else:
        print("  Invalid choice. Cancelled.")
        conn.close()
        sys.exit(1)

    conn.close()


def cmd_keys():
    """Print dashboard_key and sync_token. Sensitive — do not paste into
    screenshots, chat transcripts, or shared terminals."""
    init_db()

    if len(sys.argv) >= 3 and sys.argv[2] == "--rotate":
        import secrets
        new_key = secrets.token_hex(32)
        conn = get_conn()
        set_setting(conn, "dashboard_key", new_key)
        conn.close()
        print()
        print(f"  New dashboard_key: {new_key}")
        print(f"  Update this in your browser localStorage and any scripts.")
        print()
        return

    if len(sys.argv) >= 3 and sys.argv[2] in ("--set-provider", "--set-anthropic"):
        # --set-anthropic is a hidden backwards-compat alias that goes
        # straight to the Anthropic path.
        force_anthropic = sys.argv[2] == "--set-anthropic"
        _setup_fix_provider(force_anthropic=force_anthropic)
        return

    conn = get_conn()
    dk = get_setting(conn, "dashboard_key") or "(not set)"
    st = get_setting(conn, "sync_token") or "(not set)"
    conn.close()
    print()
    print("  These values grant full write access to your dashboard.")
    print("  Keep them private. Do not share, screenshot, or commit them.")
    print()
    print(f"  dashboard_key : {dk}")
    print(f"     → paste into the browser prompt when an admin button returns 401")
    print()
    print(f"  sync_token    : {st}")
    print(f"     → authenticates non-secret telemetry sync to a dashboard host")
    print()


def cmd_claude_ai():
    """Show claude.ai browser tracking status for all accounts.

    v5 clean architecture: this is now a read-only status view. There is no
    longer any polling (so "last polled" reads "never" for legacy rows) and
    no `--setup` / session-key intake. Browser data comes from the no-cookie
    extension; see `burnctl` dashboard → Browser activity."""
    init_db()

    conn = get_conn()
    accounts = get_claude_ai_accounts_all(conn)

    if not accounts:
        print("No claude.ai accounts configured.")
        conn.close()
        return

    print()
    for a in accounts:
        aid = a["account_id"]
        label = a.get("label", aid)
        status = a.get("status", "unconfigured")
        plan = a.get("plan", "max")
        last_polled = a.get("last_polled")

        poll_ago = ""
        if last_polled:
            diff = int(time.time()) - last_polled
            if diff < 60:
                poll_ago = f"{diff}s ago"
            elif diff < 3600:
                poll_ago = f"{diff // 60}m ago"
            else:
                poll_ago = f"{diff // 3600}h ago"
        else:
            poll_ago = "never"

        snap = get_latest_claude_ai_snapshot(conn, aid)

        if status == "unconfigured":
            print(f"  {label}: unconfigured")
        elif status == "expired":
            print(f"  {label}: SESSION EXPIRED | last polled {poll_ago}")
        elif status == "active" and snap:
            if plan == "pro" and snap.get("messages_limit", 0) > 0:
                print(f"  {label}: {snap['messages_used']}/{snap['messages_limit']} messages | last polled {poll_ago} | ACTIVE")
            else:
                print(f"  {label}: {snap.get('pct_used', 0):.1f}% window used | last polled {poll_ago} | ACTIVE")
        else:
            err = a.get("last_error", "unknown")
            print(f"  {label}: {status} | last polled {poll_ago} | {err}")

    print()
    conn.close()


def cmd_audit():
    """`burnctl audit [project]` — JSONL waste-pattern audit."""
    from analyzer import audit_project
    project = sys.argv[2] if len(sys.argv) >= 3 else None
    r = audit_project(project)

    label = f"— {project}" if project else "(all projects)"
    print()
    print(f"=== burnctl audit {label} ===")
    print(f"Sessions analyzed: {r['sessions_analyzed']}")
    if r["sessions_analyzed"] == 0:
        print("No JSONL sessions found.")
        return

    print()
    print("Top waste bins (by tokens):")
    for bin_name, data in r["top_waste"]:
        if data["count"] > 0:
            print(f"  {bin_name:20} {data['count']:>5} occurrences  {data['tokens']:>10,} tokens")

    if not r["prescriptions"]:
        print()
        print("No prescriptions — nothing actionable detected.")
        return

    print()
    print("Prescriptions:")
    for p in r["prescriptions"]:
        print()
        print(f"  [{p['severity']}] {p['title']}  ({p['bin']})")
        print(f"  Occurrences: {p['occurrences']}   Wasted tokens: {p['wasted_tokens']:,}")
        print(f"  Why: {p['why']}")
        print(f"  CLAUDE.md fix:")
        for line in p["claude_md_fix"].split("\n"):
            print(f"    {line}")


def cmd_fix_start():
    """`burnctl fix start "description" --project X` — start a measurement."""
    import argparse
    parser = argparse.ArgumentParser(prog="burnctl fix start")
    parser.add_argument("description", help="Description of the fix")
    parser.add_argument("--project", required=True, help="Project name (LIKE %%X%% match)")
    args = parser.parse_args(sys.argv[3:])
    from fix_measurement import start_fix
    start_fix(args.description, args.project)


def cmd_fix_result():
    """`burnctl fix result <id>` — show delta for a measurement."""
    if len(sys.argv) < 4:
        print("Usage: burnctl fix result <measurement_id>")
        sys.exit(1)
    try:
        mid = int(sys.argv[3])
    except ValueError:
        print(f"Invalid measurement ID: {sys.argv[3]}")
        sys.exit(1)
    from fix_measurement import check_fix
    check_fix(mid)


def _no_db_friendly_exit():
    """Shared friendly message when no burnctl DB exists yet. Exits 0."""
    print("No burnctl database found.")
    print("Run `burnctl scan` from your project directory first.")
    sys.exit(0)


def cmd_burnrate():
    """Print live burn rate (tokens/min, $/min, $/hr projected)."""
    from burn_rate import get_burn_rate, resolve_db_path, DB_DEFAULT
    from peak_hour import get_peak_status
    peak = get_peak_status()
    print(peak["message"])
    if peak["in_peak"]:
        print(f"   {peak['detail']}")
    print()
    if resolve_db_path(DB_DEFAULT) is None:
        _no_db_friendly_exit()
    br = get_burn_rate()
    if "error" in br:
        print(f"ERROR: {br['error']}")
        sys.exit(1)
    print(f"Burn rate (last {br['window_minutes']} min):")
    print(f"  {br['tokens_per_min']} tokens/min")
    print(f"  ${br['cost_per_min']}/min  (${br['cost_per_hour']}/hr projected)")
    print(f"  {br['sessions_active']} active sessions")


def cmd_peak_hours():
    """`burnctl peak-hours` — peak hour window status."""
    from peak_hour import print_peak_status
    print_peak_status()


def cmd_resume_audit():
    """`burnctl resume-audit [days]` — scan JSONL for cache-bust signals."""
    from resume_audit import run_resume_audit
    days = 30
    if len(sys.argv) >= 3:
        try:
            days = int(sys.argv[2])
        except ValueError:
            pass
    run_resume_audit(days)


def cmd_import_chats():
    """`burnctl import-chats <conversations.json> --account LABEL`.

    Ingests a user-initiated claude.ai Data Export. Replaces the EDR-flagged
    Chrome-History reader dropped from the tarball in v4.5.8; argument parsing
    lives in the module so the same entry point works standalone.
    """
    from browser_chat_import import cmd_import_chats as _run
    sys.exit(_run(sys.argv[2:]))


def cmd_variance():
    """`burnctl variance [project]` — session cost variance profiler."""
    from variance_profiler import run_variance
    project = sys.argv[2] if len(sys.argv) >= 3 else None
    run_variance(project)


def _arg_days(default=30):
    """Helper: parse `<cmd> <days>` from sys.argv, fall back to default."""
    if len(sys.argv) >= 3:
        try:
            return int(sys.argv[2])
        except ValueError:
            return default
    return default


def cmd_subagent_audit():
    """`burnctl subagent-audit [days]` — subagent cost + chain-depth."""
    from subagent_audit import run_subagent_audit
    run_subagent_audit(_arg_days(30))


def cmd_overhead_audit():
    """`burnctl overhead-audit [days]` — session startup overhead."""
    from overhead_audit import run_overhead_audit
    run_overhead_audit(_arg_days(30))


def cmd_rerun_audit():
    """`burnctl rerun-audit [days]` — subagent work paid for twice."""
    from rerun_audit import run_rerun_audit
    run_rerun_audit(_arg_days(30))


def cmd_compact_audit():
    """`burnctl compact-audit [days]` — compaction rate per project."""
    from compact_audit import run_compact_audit
    run_compact_audit(_arg_days(30))


def cmd_fix_scoreboard():
    """`burnctl fix-scoreboard` — detect → fix → measure → prove."""
    from fix_scoreboard import run_fix_scoreboard
    run_fix_scoreboard()


def cmd_work_timeline():
    """`burnctl work-timeline [--days N]` — unified CC + browser work timeline."""
    from work_timeline import run_work_timeline, _parse_days
    run_work_timeline(_parse_days(sys.argv))


def cmd_qa():
    """`burnctl qa` — run the daily QA suite, print summary, save reports."""
    import daily_qa
    daily_qa.main()


def cmd_claudemd_audit():
    """`burnctl claudemd-audit` — find dead rules in CLAUDE.md files."""
    from claudemd_audit import run_claudemd_audit
    run_claudemd_audit()


def cmd_mcp_audit():
    """`burnctl mcp-audit` — find orphan MCP servers never called in 30d."""
    from mcp_audit import run_mcp_audit
    run_mcp_audit()


def cmd_why_limit():
    """`burnctl why-limit` — explain current 5-hour window usage."""
    from why_limit import main as why_limit_main
    sys.exit(why_limit_main())


def _fmt_pct_signed(pct):
    if pct is None:
        return "—"
    sign = "+" if pct > 0 else ""
    return f"{sign}{pct:.0f}%"


def _fmt_arrow(pct):
    if pct is None:
        return "→"
    if pct > 0.5:
        return "↑"
    if pct < -0.5:
        return "↓"
    return "→"


def cmd_daily():
    """`burnctl daily` — one-shot daily brief (overhead, burn, recommendations)."""
    from daily_report import build_daily_brief
    brief = build_daily_brief()

    bar = "─" * 49
    print()
    print(f"  {bar}")
    print(f"    burnctl daily brief — {brief['weekday']} {brief['date']}")
    print(f"  {bar}")
    print()

    baseline = brief.get("baseline") or {}
    runtime = brief.get("runtime") or {}
    if baseline.get("available"):
        pct = baseline.get("delta_pct")
        delta_str = f"({_fmt_pct_signed(pct)} vs yesterday)" if pct is not None else ""
        print(f"    OVERHEAD TODAY     {baseline['tokens']:,} tokens  {delta_str}")
    else:
        print(f"    OVERHEAD TODAY     (data unavailable — first scan pending)")
    if runtime.get("available"):
        dod = runtime.get("dod_pct")
        dod_str = f"({_fmt_pct_signed(dod)} DoD)" if dod is not None else ""
        print(f"    RUNTIME BURN       {runtime['tokens']:,} tokens   {dod_str}")
        cost_label = runtime.get("cost_label") or "EST. DAILY COST"
        cost_note = runtime.get("cost_note") or ""
        # pad label to 18 chars so the dollar value column stays aligned
        label_col = f"{cost_label:<18}"
        suffix = f"  {cost_note}" if cost_note else ""
        print(f"    {label_col} ${runtime.get('est_cost_usd', 0.0):.2f}{suffix}")
    else:
        print(f"    RUNTIME BURN       (data unavailable)")
    print()

    # What changed (baseline)
    print("    WHAT CHANGED (BASELINE)")
    added = (baseline.get("added_sources") or []) if baseline.get("available") else []
    grown = (baseline.get("grown_sources") or []) if baseline.get("available") else []
    if not added and not grown:
        print("      No baseline changes since yesterday")
    else:
        for s in added[:5]:
            print(f"      + {s['type']}:{s['name']} ({s['tokens']:,} tokens)")
        for s in grown[:5]:
            print(f"      ↑ {s['type']}:{s['name']} (+{s['delta_tokens']:,} tokens)")
    print()

    # Top actions today
    print("    TOP ACTIONS TODAY")
    recs = brief.get("recommendations") or []
    if not recs:
        print("      All clear — no recommendations today")
    else:
        for r in recs:
            saving = r.get("saving_usd_monthly") or 0.0
            # Skip the dollar tail if the message already mentions a
            # /mo figure — insights.py messages frequently embed the
            # same number, which read as "$X/mo (~$X/mo)" in the brief.
            already_has_money = "/mo" in (r.get("message") or "")
            tail = f" (~${saving:.2f}/mo)" if saving > 0 and not already_has_money else ""
            print(f"      {r['rank']}. {r['message']}{tail}")
    print()

    # Trends
    print("    TRENDS")
    trends = brief.get("trends") or {}
    caveat = brief.get("trend_caveat")
    if caveat:
        print(f"      ({caveat})")
    else:
        drift = trends.get("baseline_drift_7d_pct")
        dod = trends.get("dod_runtime_pct")
        wow = trends.get("wow_total_pct")
        print(f"      Baseline drift (7d):   {_fmt_arrow(drift)} {_fmt_pct_signed(drift)}")
        print(f"      DoD runtime:           {_fmt_arrow(dod)} {_fmt_pct_signed(dod)}")
        print(f"      WoW total:             {_fmt_arrow(wow)} {_fmt_pct_signed(wow)}")
    print()

    # Last action outcome
    print("    LAST ACTION OUTCOME")
    last = brief.get("last_outcome")
    if not last:
        print("      No recent action outcomes to report")
    else:
        title = last.get("title") or f"fix#{last.get('fix_id')}"
        days = last.get("days_since") or 0
        verdict = last.get("verdict") or ""
        print(f"      Fix '{title}' measured {days}d after apply — verdict: {verdict}")
    print()
    print(f"  {bar}")


def _brief_arg(flag, default=None):
    """Read `--flag VALUE` from sys.argv, else default."""
    if flag in sys.argv:
        i = sys.argv.index(flag)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


def _connect_or_exit():
    """Shared fresh-install DB guard — the single FIX-FRESH-BRIEF idiom (do NOT
    fork a second no-DB detector). Returns an open connection, or does not return:

      - no DB on any known path  -> friendly "no data yet, run scan", exit 0
      - a DB exists but can't be opened (corrupt/unreadable/perms) -> a clear
        error naming the path, exit 1 (NEVER the "no data" message)

    get_conn() returns None ONLY when no DB file exists on any known path; an
    unusable existing DB makes _open_or_create() RAISE, so the two cases are
    mechanism-distinct and can never be conflated ("no data yet" never masks a
    real failure). Every command that reads an existing DB uses this one guard.
    """
    import sqlite3
    from db import resolved_db_path
    try:
        conn = get_conn()
    except UnusableDatabase as e:
        print(unusable_db_message(e), file=sys.stderr)
        sys.exit(1)
    except (sqlite3.Error, OSError) as e:
        print(f"  burnctl: cannot open database at {resolved_db_path()}: {e}",
              file=sys.stderr)
        sys.exit(1)
    if conn is None:
        print("  No burnctl data yet. Run `burnctl scan` to ingest your Claude Code")
        print("  usage first.")
        sys.exit(0)
    return conn


def _print_last_scan_line(conn):
    """Say when the data being printed was collected, and who refreshes it.
    Used by the read-only commands so a stale table can never read as live."""
    from db import get_last_scan_recorded
    ts = get_last_scan_recorded(conn)
    if ts:
        when = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        print(f"  Last scan: {when} — run `burnctl scan` for fresh data.")
    else:
        print("  Last scan: never — run `burnctl scan` to ingest your usage first.")


def cmd_brief():
    """`burnctl brief` — proactive cross-day per-project anomaly brief."""
    if "--calibrate" in sys.argv:
        return _cmd_brief_calibrate()

    from brief import brief, SnapshotUsageSource
    from analyzer import compute_daily_snapshots

    days = int(_brief_arg("--days", 7))
    account = _brief_arg("--account", "all")
    as_json = "--json" in sys.argv

    # Fresh-install guard — the single shared idiom (no DB -> friendly exit 0;
    # unusable DB -> error naming the path, exit 1).
    conn = _connect_or_exit()
    # Refresh today's snapshot rows from the sessions table before reading.
    compute_daily_snapshots(conn, account)
    records = SnapshotUsageSource(conn).daily_records(days, account)
    # `today` MUST use the same convention compute_daily_snapshots buckets by:
    # UTC (datetime.fromtimestamp(..., tz=timezone.utc)). No tz mismatch.
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    result = brief(records, today)

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return

    projects = result["projects"]
    print()
    print(f"  burnctl brief — {result['generated_for']} (UTC)  ·  {days}d window  ·  account: {account}")
    print(f"  {'─' * 72}")
    if not projects:
        print("  No project usage in range. Run `burnctl scan` first.")
        print()
        return
    # Descriptive-first: where did today's tokens go, biggest burner first. The
    # anomaly flag is a compact marker on the row, not the reason the row exists.
    print(f"  {'PROJECT':<22} {'TODAY $':>9} {'TOKENS':>10} {'CACHE%':>7} {'vs TYPICAL':>11}")
    for p in projects:
        mv = p.get("movement")
        movement = f"×{mv:.1f}" if mv is not None else "no baseline"
        mark = "  ⚠" if p["anomaly"] else ""
        print(f"  {p['project'][:22]:<22} {p['cost']:>9.2f} {p['tokens']:>10,} "
              f"{p['cache_pct']:>6.1f}% {movement:>11}{mark}")
        if p.get("cause"):
            c = p["cause"]
            print(f"  {'':<22} └─ unusual today ({c['kind']}): {c['from']} → {c['to']} {c['unit']} (heuristic)")
    print()
    if any(p["anomaly"] for p in projects):
        print("  ⚠ = today's burn is unusual vs this project's own typical day")
        print()


def _cmd_brief_calibrate():
    """`burnctl brief --calibrate [--days N]` — READ-ONLY threshold grounding.

    Retrospectively scores every historical project-day (reusing brief's
    ``robust_score``), reports the score distribution + per-k flag-rate, and
    SUGGESTS a k. Writes NOTHING: no ``compute_daily_snapshots`` refresh, no
    config, no DB row. It suggests; the human decides."""
    from brief import calibrate, SnapshotUsageSource

    days = int(_brief_arg("--days", 365))     # full history by default (vs brief's 7)
    account = _brief_arg("--account", "all")
    as_json = "--json" in sys.argv

    conn = _connect_or_exit()  # same shared fresh-install guard as brief/admin
    # NOTE: deliberately NO compute_daily_snapshots — calibrate is read-only.
    records = SnapshotUsageSource(conn).daily_records(days, account)
    result = calibrate(records)

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
        return

    print()
    print(f"  burnctl brief --calibrate  ·  {days}d window  ·  account: {account}")
    print(f"  {'─' * 72}")
    if result["status"] == "insufficient":
        print(f"  Insufficient history to calibrate: {result['reason']}.")
        print(f"  (need >= {result['min_prior_days']} prior days for any project-day; "
              f"no suggestion emitted.)")
        print()
        return

    d = result["distribution"]
    print(f"  Scored {result['qualifying_project_days']} qualifying project-days "
          f"(>= {result['min_prior_days']} prior days each).")
    print(f"  Score distribution:  p50={d['p50']}  p90={d['p90']}  "
          f"p95={d['p95']}  p99={d['p99']}  (min={d['min']} max={d['max']})")
    print()
    print(f"  {'k':>4}  {'FLAGS':>6}  {'FLAG-RATE':>9}")
    for e in result["flag_table"]:
        mark = "  <- suggested" if e["k"] == result["suggested_k"] else ""
        print(f"  {e['k']:>4}  {e['flag_count']:>6}  {e['flag_rate']:>8.1%}{mark}")
    print()
    band = result["band"]
    print(f"  Suggested k = {result['suggested_k']}  "
          f"(flag-rate {result['suggested_flag_rate']:.1%}, target {result['target_rate']:.0%} "
          f"center of {band[0]:.0%}-{band[1]:.0%} band, in_band={result['in_band']})")
    print(f"  {result['note']}")
    print(f"  Current BRIEF_MAD_K = {result['current_k']}  →  suggested {result['suggested_k']}. "
          f"This SUGGESTS only; it does NOT write config.")
    print()


def cmd_fix_rules():
    """`burnctl fix-rules` — emit a CLAUDE.md rules block from real waste data."""
    from fix_rules import generate_claude_md_rules
    output = generate_claude_md_rules()
    print(output)

    outfile = "generated-claude-rules.txt"
    try:
        with open(outfile, "w") as f:
            f.write(output)
        print(f"Saved to {outfile}")
        print("Review, then paste into your CLAUDE.md")
    except OSError as e:
        print(f"(Could not write {outfile}: {e})")


def cmd_fix_apply():
    """`burnctl fix apply <fix_id>` — write the fix to CLAUDE.md."""
    from fix_apply import apply_fix
    if len(sys.argv) < 4:
        print("Usage: burnctl fix apply <fix_id>")
        sys.exit(1)
    try:
        fix_id = int(sys.argv[3])
    except ValueError:
        print(f"Invalid fix id: {sys.argv[3]}")
        sys.exit(1)
    apply_fix(fix_id)


def cmd_loops():
    """Detect retry-loop activity (5+ sessions in 10 min, avg gap < 60s)."""
    from burn_rate import detect_loops, resolve_db_path, DB_DEFAULT
    if resolve_db_path(DB_DEFAULT) is None:
        _no_db_friendly_exit()
    loops = detect_loops()
    if not loops:
        print("✓ No retry loops detected in last 10 min")
        return
    print(f"⚠  {len(loops)} loop(s) detected:")
    for lp in loops:
        print(f"  {lp['project']}: {lp['session_count']} sessions, "
              f"avg gap {lp['avg_gap_seconds']}s, "
              f"${lp['total_cost_usd']}  [{lp['severity']}]")


def cmd_block():
    """Show 5-hour block totals (observed only — no quota inference)."""
    from burn_rate import get_block_status, resolve_db_path, DB_DEFAULT
    if resolve_db_path(DB_DEFAULT) is None:
        _no_db_friendly_exit()
    block = get_block_status()
    if "error" in block:
        print(f"ERROR: {block['error']}")
        sys.exit(1)
    print(f"5-hour block (observed):")
    print(f"  Tokens used:   {block['block_tokens_used']:,}")
    print(f"  Cost:          ${block['block_cost_usd']}")
    print(f"  Sessions:      {block['session_count']}")
    if block.get("block_resets_in"):
        print(f"  Window rolls:  {block['block_resets_in']}")
    print(f"  {block['note']}")


def cmd_statusline():
    """One-line statusline output for Claude Code statusline hooks.

    Claude Code pipes a JSON payload on stdin (model, workspace.current_dir,
    context_window.used_percentage, ...). When present we render the
    project-aware live context gauge from that native field. When stdin is
    empty (manual `burnctl statusline`), fall back to the burn-rate line so
    the command still works outside the hook.
    """
    import sys
    import json
    payload = None
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read()
            if raw.strip():
                payload = json.loads(raw)
        except (ValueError, OSError):
            payload = None
    if payload is not None:
        from burn_rate import statusline_gauge
        print(statusline_gauge(payload))
    else:
        from burn_rate import statusline
        print(statusline())


def cmd_coach():
    """`burnctl coach [--project X]` — one-line session-end habit teaching.

    Celebration-first, grounded in waste_events counts. No LLM, one aggregate
    query. Resolves the project from cwd (mirrors statusline) unless --project
    is given. Prints nothing when silenced or there's nothing worth saying.
    """
    import coach as _coach
    project = None
    if "--project" in sys.argv:
        i = sys.argv.index("--project")
        if i + 1 < len(sys.argv):
            project = sys.argv[i + 1]
    if not project:
        try:
            from burn_rate import _cached_project_map
            from scanner import resolve_project
            project, _account = resolve_project(os.getcwd(), _cached_project_map())
        except Exception:
            from config import UNKNOWN_PROJECT
            project = UNKNOWN_PROJECT
    line = _coach.coach_line(project)
    if line:
        print(line)


def cmd_version_check():
    """`burnctl version-check` — flag known-bad Claude Code versions."""
    from version_check import run_version_check
    run_version_check()


def cmd_admin_prune_scan_state():
    """`burnctl admin prune-scan-state [--dry-run]` — remove scan_state
    rows whose source JSONL no longer exists on disk (F-02 cleanup).
    Hot-path integration deferred."""
    dry_run = "--dry-run" in sys.argv
    from scanner import _prune_orphaned_scan_state
    # Fresh-install guard — same shared idiom as brief (no DB -> friendly exit 0;
    # nothing to prune when there is no data yet).
    conn = _connect_or_exit()
    try:
        n = _prune_orphaned_scan_state(conn, dry_run=dry_run)
        if dry_run:
            print(f"[dry-run] would prune {n} orphaned scan_state rows")
        else:
            conn.commit()
            print(f"Pruned {n} orphaned scan_state rows")
    finally:
        conn.close()


COMMANDS = {
    "dashboard": (cmd_dashboard, "Start the dashboard server on :8080 (127.0.0.1 only)"),
    "init": (cmd_init, "First-run setup wizard (3 questions, then start)"),
    "scan": (cmd_scan, "Scan JSONL for new sessions; --reprocess re-tags existing ones"),
    "show-other": (cmd_show_other, "List the source paths of sessions tagged 'Other'"),
    "stats": (cmd_stats, "Per-account stats table for the last 30 days (read-only)"),
    "daily": (cmd_daily, "One-shot daily brief (baseline overhead, DoD/WoW, top actions)"),
    "brief": (cmd_brief, "Per-project anomaly brief; --days N --account X --json"),
    "insights": (cmd_insights, "Show active insights"),
    "window": (cmd_window, "Show 5-hour window status"),
    "export": (cmd_export, "Export the last 30 days to CSV"),
    "import-chats": (cmd_import_chats, "Import a claude.ai Data Export; --dry-run --json --db"),
    "waste": (cmd_waste, "Run waste-pattern detection and print a summary"),
    "fixes": (cmd_fixes, "List recorded fixes with their current status"),
    "measure": (cmd_measure, "Measure a fix by id, or --auto for every pending one"),
    "mcp": (cmd_mcp, "Print the MCP settings.json snippet and smoke-test it"),
    "keys": (cmd_keys, "Print dashboard_key / sync_token; --rotate, --set-provider"),
    "claude-ai": (cmd_claude_ai, "Show claude.ai browser tracking status (read-only)"),
    "realstory": (cmd_realstory, "Per-project cost story; requires --project X"),
    "backup": (cmd_backup, "Hot-copy the DB to ~/.burnctl/backups; --output, --quiet"),
    "restore": (cmd_restore, "Restore from a backup file; --file PATH"),
    "burnrate": (cmd_burnrate, "Live burn rate (tokens/min, $/hr) over the last 5 min"),
    "loops": (cmd_loops, "Detect retry-loop activity in the last 10 min"),
    "block": (cmd_block, "5-hour rolling block totals (observed; no quota guess)"),
    "statusline": (cmd_statusline, "One-line output for a Claude Code statusline hook"),
    "coach": (cmd_coach, "One-line habit coaching from your waste events"),
    "audit": (cmd_audit, "Audit JSONL sessions for waste patterns; [project]"),
    "version-check": (cmd_version_check, "Flag known-bad Claude Code versions + interceptor"),
    "peak-hours": (cmd_peak_hours, "Peak-hour status (Mon-Fri 13:00-19:00 UTC)"),
    "resume-audit": (cmd_resume_audit, "Scan JSONL for cache-bust signals; [days]"),
    "variance": (cmd_variance, "Session cost variance profiler (CV); [project]"),
    "subagent-audit": (cmd_subagent_audit, "Subagent cost split + chain depth; [days]"),
    "overhead-audit": (cmd_overhead_audit, "Session startup overhead per project; [days]"),
    "compact-audit": (cmd_compact_audit, "Compaction rate per project; [days]"),
    "rerun-audit": (cmd_rerun_audit, "Subagent work re-run after compaction; [days]"),
    "fix-scoreboard": (cmd_fix_scoreboard, "Detect-fix-measure-prove loop, per fix and total"),
    "scoreboard": (cmd_fix_scoreboard, "Alias for fix-scoreboard"),
    "work-timeline": (cmd_work_timeline, "Unified CC + browser work timeline; --days N"),
    "qa": (cmd_qa, "Daily QA suite — WOW/OK/DOD per command"),
    "claudemd-audit": (cmd_claudemd_audit, "Find dead CLAUDE.md rules (no matching waste)"),
    "mcp-audit": (cmd_mcp_audit, "Find orphan MCP servers (configured, never called)"),
    "why-limit": (cmd_why_limit, "Explain the current 5-hour window — where tokens went"),
    "fix-rules": (cmd_fix_rules, "Emit a CLAUDE.md rules block from your waste events"),
    "fix add": (cmd_fix_add, "Interactively record a new fix (captures a baseline)"),
    "fix generate": (cmd_fix_generate, "Generate a rule for a waste event via the API"),
    "fix start": (cmd_fix_start, 'Start a measurement: "desc" --project X'),
    "fix result": (cmd_fix_result, "Show the before/after delta for a measurement id"),
    "fix apply": (cmd_fix_apply, "Append a fix to CLAUDE.md and mark it measuring"),
    "admin prune-scan-state": (cmd_admin_prune_scan_state,
                               "Prune scan_state rows whose JSONL is gone; --dry-run"),
}
"""THE command list: name -> (handler, one-line description).

Three readers, one source. _dispatch() routes with it, render_help() builds
`burnctl --help` from it, and `cli.py --commands` feeds bin/burnctl.js so the
help an npm user sees is the same list. Section C of the 2026-12-01 audit
found the three hand-kept copies 14 and 8 commands apart; a new command is now
undocumented only if it is also undispatched.

Two-word keys are dispatched by the `fix` / `admin` branches in _dispatch().
"""

_COL = max(len(k) for k in COMMANDS) + 2


def render_help():
    """`burnctl --help`, with the command list rendered from COMMANDS."""
    lines = [HELP_HEADER]
    for name, (_handler, desc) in COMMANDS.items():
        lines.append(f"  {name:<{_COL}}{desc}")
    lines.append(HELP_FOOTER)
    return "\n".join(lines)


def render_command_lines():
    """The command list as `name<TAB>description` — the machine-readable form
    bin/burnctl.js reads so the npm help cannot drift from this dict."""
    return "\n".join(f"{name}\t{desc}" for name, (_h, desc) in COMMANDS.items())


def main():
    """Entry point. The ONE place an unusable DB becomes a user-facing line:
    _dispatch() and everything it calls may let UnusableDatabase propagate
    rather than each command growing its own guard (the BUG-1 class fix --
    7 of 8 commands used to traceback here)."""
    try:
        _dispatch()
    except UnusableDatabase as e:
        print(unusable_db_message(e), file=sys.stderr)
        sys.exit(1)


def _dispatch():
    if len(sys.argv) < 2 or sys.argv[1] in ("--help", "-h", "help"):
        print(render_help())
        sys.exit(0)

    if sys.argv[1] == "--commands":
        # Machine-readable list for bin/burnctl.js's help.
        print(render_command_lines())
        sys.exit(0)

    if sys.argv[1] in ("--version", "-v"):
        print(VERSION)
        sys.exit(0)

    cmd = sys.argv[1].lower()

    # Two-word commands: `fix add | generate <id> | start ... | result <id> | apply <id>`
    if cmd == "fix":
        sub = sys.argv[2] if len(sys.argv) >= 3 else ""
        if sub == "add":
            cmd_fix_add()
            return
        if sub == "generate":
            cmd_fix_generate()
            return
        if sub == "start":
            cmd_fix_start()
            return
        if sub == "result":
            cmd_fix_result()
            return
        if sub == "apply":
            cmd_fix_apply()
            return
        if sub in ("-h", "--help", "help", ""):
            print("Usage:")
            print("  python3 cli.py fix add")
            print("  python3 cli.py fix generate <waste_event_id>")
            print('  python3 cli.py fix start "<description>" --project X')
            print("  python3 cli.py fix result <measurement_id>")
            print("  python3 cli.py fix apply <fix_id>")
            sys.exit(0)
        print("Usage:")
        print("  python3 cli.py fix add")
        print("  python3 cli.py fix generate <waste_event_id>")
        print('  python3 cli.py fix start "<description>" --project X')
        print("  python3 cli.py fix result <measurement_id>")
        print("  python3 cli.py fix apply <fix_id>")
        sys.exit(1)

    # Two-word commands: `admin prune-scan-state [--dry-run]`
    if cmd == "admin":
        sub = sys.argv[2] if len(sys.argv) >= 3 else ""
        if sub == "prune-scan-state":
            cmd_admin_prune_scan_state()
            return
        if sub in ("-h", "--help", "help", ""):
            print("Usage:")
            print("  python3 cli.py admin prune-scan-state [--dry-run]")
            sys.exit(0)
        print(f"Unknown admin subcommand: {sub}")
        print("Usage:")
        print("  python3 cli.py admin prune-scan-state [--dry-run]")
        sys.exit(1)

    commands = {name: entry[0] for name, entry in COMMANDS.items()
                if " " not in name}

    handler = commands.get(cmd)
    if handler:
        handler()
    else:
        print(f'burnctl: unknown command "{cmd}"', file=sys.stderr)
        print('Run `burnctl --help` for the command list.', file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()

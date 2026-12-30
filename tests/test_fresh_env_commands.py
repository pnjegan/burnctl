"""Permanent fresh-install harness (docs/goals/HARDEN-NONE-CONN.md).

Auto-discovers EVERY command from cli.py's ``commands`` dict at runtime and runs
each in a genuinely isolated fresh environment (temp HOME, temp cwd, only the
shipped files, no DB, no ~/.burnctl, no pm2), in two scenarios:

  A. no DB at all           (the very first run after install)
  B. after db.init_db()     (the state right after `burnctl scan` creates the DB)

and asserts NO command tracebacks in either. Because the command list is derived
from the dict, a future command that crashes on a fresh install FAILS THIS SUITE
automatically — it can never silently miss command #21.

This is behaviour-driven (run it, see what breaks), not a static grep of
get_conn() sites: it also catches non-DB fresh-install failures (a module missing
from the npm tarball, an interactive command with no tty, a query against a table
init_db never creates).

Isolation: the sandboxed subprocess's resolved DB path is always inside the temp
dir, so it can never open the real DB; BURNCTL_BACKUP_DIR is pinned to the sandbox
so `backup`'s hardcoded path (BLOCKER-3, out of scope) can't escape. Stdlib only.
"""
import concurrent.futures
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_DB = os.path.join(REPO, "data", "usage.db")

# Commands that start a long-running server or shell out to the network; a
# bounded run that does not traceback is a pass (they are not fresh-install
# crashes). Everything else must return promptly.
_SLOW = {"dashboard", "init", "mcp", "qa"}


def discover_commands(src=None):
    """Parse the single-word keys of cli.py's ``COMMANDS = { ... }`` dict
    literal -- the one list that cli.py dispatches with and renders both helps
    from. Passing ``src`` lets the auto-discovery test prove a NEW entry is
    picked up. Two-word keys (``fix add``, ``admin prune-scan-state``) are
    skipped: this harness runs each command bare."""
    if src is None:
        src = open(os.path.join(REPO, "cli.py")).read()
    body = re.search(r"\nCOMMANDS = (\{.*?\n\})", src, re.S).group(1)
    return re.findall(r'^\s+"([a-z0-9-]+)":', body, re.M)


def _sha(p):
    if not os.path.exists(p):
        return None
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def _pm2_burnctl_running():
    try:
        out = subprocess.run(["pm2", "jlist"], capture_output=True, text=True, timeout=10)
        return out.returncode == 0 and any(
            p.get("name") == "burnctl" for p in json.loads(out.stdout or "[]"))
    except (FileNotFoundError, ValueError, subprocess.SubprocessError, OSError):
        return False


def _build_shipped_tree():
    """Copy exactly the npm-shipped files into a fresh temp dir (no data/)."""
    tmp = tempfile.mkdtemp(prefix="hnc-cmd-")
    files = json.load(open(os.path.join(REPO, "package.json")))["files"]
    cwd = os.getcwd(); os.chdir(REPO)
    try:
        for pat in files:
            for s in glob.glob(pat):
                d = os.path.join(tmp, s)
                os.makedirs(os.path.dirname(d) or tmp, exist_ok=True)
                (shutil.copytree if os.path.isdir(s) else shutil.copy2)(
                    s, d, **({"dirs_exist_ok": True} if os.path.isdir(s) else {}))
    finally:
        os.chdir(cwd)
    home = os.path.join(tmp, "home"); os.makedirs(home)
    return tmp, home


def _db_path_in(tmp, env):
    """Where THIS install puts its database -- asked, not assumed.

    The sandboxes used to hardcode os.path.join(tmp, "data", "usage.db"), which
    silently encoded the package-local layout that db._default_db_path() exists
    to stop creating: with the DB now created under the sandbox's own HOME, that
    literal named a file nobody writes. Asking the app is the repo's own remedy
    for the pattern (rule A11, tests/test_friction_remedies_contract.py:26) and
    leaves these tests indifferent to where resolution lands next.
    """
    r = subprocess.run([sys.executable, "-c", "import db; print(db.DB_PATH)"],
                       cwd=tmp, env=env, capture_output=True, text=True,
                       timeout=30, check=True)
    path = r.stdout.strip().splitlines()[-1]
    # Containment, asserted rather than assumed. The literal these callers used
    # to hardcode was inside the sandbox BY CONSTRUCTION; an answer from the app
    # is not, so without this a resolution bug could silently point a test at
    # the real ~/.burnctl database -- and tests that checksum the file before
    # and after a command would then be racing the live daemon and passing
    # vacuously. realpath both sides: macOS mkdtemp yields /var/... while the
    # app resolves /private/var/...
    roots = [os.path.realpath(p) for p in (tmp, env.get("HOME") or tmp)]
    assert any(os.path.realpath(path).startswith(r) for r in roots), (
        f"sandbox DB path escaped the sandbox: {path} not under any of {roots}")
    return path


def _env(home):
    # BURNCTL_PIDFILE keeps the dashboard's single-instance lock inside the
    # sandbox. /tmp is outside the sandbox tree, so without it the LIVE
    # daemon's pidfile makes a sandboxed `dashboard` exit "already running"
    # before it reaches the DB -- and two parallel sandboxes would block each
    # other. BROWSER: a bare `dashboard` really starts now, and would open a
    # tab on the machine running the suite; `true` swallows that.
    return {"PATH": os.environ.get("PATH", ""), "HOME": home, "BROWSER": "true",
            "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
            "BURNCTL_BACKUP_DIR": os.path.join(home, "backups"),
            "BURNCTL_PIDFILE": os.path.join(home, "burnctl.pid")}


def _run_command(args, populate=False):
    """Run one command in its own fresh shipped-tree env. Returns (label, tb, tail).
    populate=True first runs db.init_db() (scenario B)."""
    tmp, home = _build_shipped_tree()
    try:
        env = _env(home)
        if populate:
            subprocess.run([sys.executable, "-c", "import db; db.init_db()"],
                           cwd=tmp, env=env, capture_output=True, timeout=30)
        timeout = 6 if args[0] in _SLOW else 25
        with open(os.devnull, "rb") as dn:
            try:
                p = subprocess.run([sys.executable, "cli.py", *args], cwd=tmp,
                                   env=env, stdin=dn, capture_output=True,
                                   text=True, timeout=timeout)
                err = p.stderr
            except subprocess.TimeoutExpired as e:
                err = e.stderr or ""  # slow/server: a timeout is not a traceback
                if isinstance(err, bytes):
                    err = err.decode("utf-8", "replace")
        tb = "Traceback (most recent call last)" in err
        tail = "\n".join(err.strip().splitlines()[-3:])
        return (" ".join(args), tb, tail)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _seed_claude_md(tmp, home):
    """A user-level CLAUDE.md inside the sandbox HOME.

    `claudemd-audit` returns before its DB read when it finds no CLAUDE.md to
    audit, and CLAUDE.md is not in the npm tarball -- so in a bare sandbox it
    exited 0 and its real unusable-DB behaviour was never asserted. Giving it
    the one input it needs makes the command reach the DB.
    """
    d = os.path.join(home, ".claude")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "CLAUDE.md"), "w", encoding="utf-8") as fh:
        fh.write("# sandbox rules\n\n- Never read the same file twice\n")


# Per-command sandbox seeding: what a command needs in order to GET to its DB
# read. Without this, a command that short-circuits on missing input looks
# like a command that does not use the DB.
_SEED = {"claudemd-audit": _seed_claude_md}


def _run_command_corrupt(cmd):
    """Run one command in a fresh shipped tree whose data/usage.db is garbage.
    Returns (cmd, returncode, traceback?, combined output)."""
    return _run_command_corrupt_with_root(cmd)[:4]


def _run_command_corrupt_with_root(cmd):
    """Same run as _run_command_corrupt, plus the sandbox root it ran in.
    Returns (cmd, returncode, traceback?, combined output, root, realpath(root)),
    the root pair captured before cleanup removes the directory."""
    tmp, home = _build_shipped_tree()
    root, real_root = tmp, os.path.realpath(tmp)
    try:
        os.makedirs(os.path.join(tmp, "data"), exist_ok=True)
        with open(os.path.join(tmp, "data", "usage.db"), "wb") as fh:
            fh.write(b"garbage, not a sqlite database")
        if cmd in _SEED:
            _SEED[cmd](tmp, home)
        # Generous, because these assertions must not be satisfied by a
        # timeout: `dashboard` and `mcp` now validate the DB and exit in
        # milliseconds, but Python startup under 8 parallel sandboxes can
        # exceed a tight bound, which made a 6s limit load-sensitive.
        timeout = 60 if cmd in _SLOW else 25
        with open(os.devnull, "rb") as dn:
            try:
                p = subprocess.run([sys.executable, "cli.py", cmd], cwd=tmp,
                                   env=_env(home), stdin=dn, capture_output=True,
                                   text=True, timeout=timeout)
                rc, out, err = p.returncode, p.stdout, p.stderr
            except subprocess.TimeoutExpired as e:
                rc = None  # slow/server command: a timeout is not a traceback
                out = (e.stdout or b"").decode("utf-8", "replace") if isinstance(
                    e.stdout, bytes) else (e.stdout or "")
                err = (e.stderr or b"").decode("utf-8", "replace") if isinstance(
                    e.stderr, bytes) else (e.stderr or "")
        return (cmd, rc, "Traceback (most recent call last)" in err, out + err,
                root, real_root)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# Commands that never open the DB — they read ~/.claude JSONL or static config
# only. Measured against a garbage sandbox DB: each exits 0 and reports no DB
# error. They must still never traceback.
_NO_DB = {"audit", "mcp-audit", "peak-hours", "rerun-audit", "resume-audit",
          "version-check"}
# `statusline` is a prompt hook firing every ~300ms: it only ever prints one
# line and must keep exit 0. It still has to NAME an unreadable DB rather than
# print zeros, which test_statusline_names_unusable_db asserts.
_PROMPT_SAFE = {"statusline"}
# Commands that validate their arguments and exit before any DB open.
_USAGE_FIRST = {"import-chats", "measure", "realstory", "restore"}
# Commands exempt from the unusable-DB assertion: NONE. Kept as an empty set
# because the exemption is the thing worth stating. All three former members
# left once each validated the DB before doing its expensive work -- `mcp`
# before spawning its smoke test, `dashboard` before taking its lock and port
# (with BURNCTL_PIDFILE moving that lock inside the sandbox), and `qa` before
# its ~20-npx sweep. See tests/test_mcp_unusable_db.py,
# tests/test_dashboard_pidfile_isolation.py, tests/test_qa_unusable_db.py.
_UNCOSTED = set()


def db_backed_commands():
    """The discovered commands that do open the DB — every one must report an
    unusable DB with the single shared message."""
    return sorted(set(discover_commands()) - _NO_DB - _USAGE_FIRST
                  - _UNCOSTED - _PROMPT_SAFE)


def _run_all(commands, populate):
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_run_command, [c], populate): c for c in commands}
        for f in concurrent.futures.as_completed(futs):
            results.append(f.result())
    return results


class TestFreshEnvCommands(unittest.TestCase):

    def test_auto_discovery_from_commands_dict(self):
        # A new command added to the dict is discovered automatically — proven by
        # feeding a synthetic source with a stub entry.
        stub_src = (
            '\nCOMMANDS = {\n'
            '    "brief": (cmd_brief, "Brief"),\n'
            '    "totally-new-cmd": (cmd_stub, "Stub"),\n'
            '    "fix add": (cmd_fix_add, "Two-word, not run bare"),\n'
            '}\n'
        )
        found = discover_commands(stub_src)
        self.assertIn("totally-new-cmd", found)
        self.assertNotIn("fix add", found)
        # And the REAL dict yields the known commands + a sane count.
        real = discover_commands()
        for expected in ("brief", "coach", "fix-rules", "scan", "stats"):
            self.assertIn(expected, real)
        self.assertGreaterEqual(len(real), 30)

    def test_no_command_crashes_on_pristine_fresh_install(self):
        # Scenario A: no DB at all.
        crashes = [(c, tail) for c, tb, tail in
                   _run_all(discover_commands(), populate=False) if tb]
        self.assertEqual(crashes, [], f"commands tracebacked on a no-DB install: {crashes}")

    def test_no_command_crashes_after_init_db(self):
        # Scenario B: DB exists via init_db() but is empty (post-`scan`).
        crashes = [(c, tail) for c, tb, tail in
                   _run_all(discover_commands(), populate=True) if tb]
        self.assertEqual(crashes, [], f"commands tracebacked on an empty DB: {crashes}")

    def test_unusable_db_named_error_not_no_data(self):
        # A corrupt DB must produce ONE clear path-naming error + non-zero exit
        # for EVERY DB-backed command, NEVER a traceback and never the
        # "no data yet" message. Driven off the discovered command list, so a
        # new DB-backed command is covered the day it is added.
        cmds = discover_commands()
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            results = {r[0]: r for r in ex.map(_run_command_corrupt, cmds)}

        self.assertEqual([c for c in cmds if results[c][2]], [],
                         "commands tracebacked on an unusable DB")

        for cmd in cmds:
            _, rc, _, out = results[cmd]
            low = out.lower()
            # The raw sqlite wording may only ever reach a user inside the
            # single burnctl line.
            if "file is not a database" in low:
                self.assertIn("cannot open database at", low, cmd)
            self.assertNotIn("no burnctl data yet", low, cmd)

        for cmd in db_backed_commands():
            _, rc, _, out = results[cmd]
            low = out.lower()
            self.assertIsNotNone(rc, f"{cmd} did not finish; output: {out!r}")
            self.assertNotEqual(rc, 0, f"{cmd} exited 0 on an unusable DB")
            self.assertIn("cannot open database at", low, cmd)
            self.assertIn("file is not a database", low, cmd)

    def test_statusline_names_unusable_db(self):
        # The prompt hook keeps exit 0, but never reports zeros off a DB it
        # could not read.
        cmd, rc, tb, out = _run_command_corrupt("statusline")
        self.assertFalse(tb, out)
        self.assertEqual(rc, 0, out)
        self.assertIn("cannot open database at", out.lower(), out)

    def test_claudemd_audit_reports_unusable_db(self):
        # It was classified as a no-DB command because it exits 0 in a BARE
        # sandbox -- it returns before its DB read when there is no CLAUDE.md
        # to audit, and CLAUDE.md is not in the npm tarball. That hid its real
        # behaviour. Seeded with the file it needs, it must report the shared
        # error like any other DB-backed command.
        cmd, rc, tb, out = _run_command_corrupt("claudemd-audit")
        self.assertFalse(tb, out)
        self.assertNotEqual(rc, 0, out)
        self.assertIn("cannot open database at", out.lower(), out)
        self.assertIn("claudemd-audit", db_backed_commands())

    def test_db_backed_command_set_is_not_vacuous(self):
        # Guards the exclusion sets above: the costed set must stay the bulk of
        # the CLI, so the test above can never pass by excluding everything.
        self.assertGreaterEqual(len(db_backed_commands()), 25)
        for expected in ("stats", "daily", "insights", "window", "waste",
                         "export", "fix-rules", "brief", "block", "burnrate",
                         "loops"):
            self.assertIn(expected, db_backed_commands())

    def test_isolation_real_db_untouched(self):
        before = _sha(REAL_DB)
        _run_command(["brief"])
        _run_command(["stats"], populate=True)
        after = _sha(REAL_DB)
        if before is None or before == after:
            return
        # The live pm2 daemon rewrites REAL_DB on its own timer; structural
        # isolation (sandbox-only resolved path) already guarantees the test can't.
        self.assertTrue(_pm2_burnctl_running(),
                        "REAL_DB changed with no live daemon — the harness may have touched it")


if __name__ == "__main__":
    unittest.main()

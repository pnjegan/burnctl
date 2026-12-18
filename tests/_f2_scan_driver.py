"""Fixture builder and scan driver for the F2 identity/attribution tests.

A separate script, not inline test code, because db.DB_PATH is resolved at
import time: the only honest way to point a scan at a disposable database is a
fresh process with BURNCTL_DB set in its environment. Every invocation below
is therefore a subprocess, and no production database is reachable from it.

Usage:
    BURNCTL_DB=<work>/usage.db python3 tests/_f2_scan_driver.py <work> build [--no-request-id]
    BURNCTL_DB=<work>/usage.db python3 tests/_f2_scan_driver.py <work> scan
    BURNCTL_DB=<work>/usage.db python3 tests/_f2_scan_driver.py <work> dump

The fixture reproduces the real Claude Code layout that this defect lives in:
a parent transcript and one of its sub-agent transcripts that SHARE a
session_id -- because sub-agent JSONL files write the parent's UUID into their
own sessionId field -- and are distinguished only by source_path.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PARENT_SID = "11111111-2222-3333-4444-555555555555"
PARENT_TOOLS = ["Bash", "Bash", "Bash"]                      # 3 -> parent row
SUBAGENT_TOOLS = ["Read", "Read", "Read", "Read", "Read", "Read", "Read"]  # 7
# A SECOND sub-agent under the same parent. Its count differs from the first so
# that a consumer collapsing with MAX() reports 7 where the truth is 7+2=9.
SUBAGENT2_TOOLS = ["Grep", "Grep"]                                         # 2


def _msg(tool_names, out_tokens):
    """One assistant message carrying tool_use blocks, in Claude Code's shape."""
    return {
        "type": "assistant",
        "sessionId": PARENT_SID,
        "timestamp": "2026-11-01T00:00:00.000Z",
        "message": {
            "model": "claude-opus-4-20250514",
            "usage": {"input_tokens": 10, "output_tokens": out_tokens},
            "content": [{"type": "tool_use", "name": n, "input": {}}
                        for n in tool_names],
        },
    }


def _write_jsonl(path, tool_names, out_tokens):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(json.dumps(_msg(tool_names, out_tokens)) + "\n")


def paths(work):
    proj = os.path.join(work, "projects", "demo")
    return (os.path.join(proj, PARENT_SID + ".jsonl"),
            os.path.join(proj, PARENT_SID, "subagents", "agent-abc123.jsonl"),
            os.path.join(proj, PARENT_SID, "subagents", "agent-def456.jsonl"))


def build(work, with_request_id=True):
    parent_file, sub_file, sub2_file = paths(work)
    _write_jsonl(parent_file, PARENT_TOOLS, 100)
    _write_jsonl(sub_file, SUBAGENT_TOOLS, 900)
    _write_jsonl(sub2_file, SUBAGENT2_TOOLS, 400)

    import db
    db.init_db()
    conn = db.get_conn()
    # One row per transcript. Same session_id, different source_path and
    # is_subagent -- the exact shape the defect collapses.
    for i, (src, is_sub) in enumerate(((parent_file, 0), (sub_file, 1),
                                       (sub2_file, 1))):
        conn.execute(
            "INSERT INTO sessions (session_id, timestamp, project, account, model,"
            " input_tokens, output_tokens, cost_usd, source_path, is_subagent,"
            " request_id, tool_call_count, prompt_quality)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (PARENT_SID, 1762000000 + i, "demo", "max", "claude-opus",
             10, 100, 1.0, src, is_sub,
             ("req-%d" % i) if with_request_id else "", 0, None))
    for f in (parent_file, sub_file, sub2_file):
        conn.execute("INSERT OR REPLACE INTO scan_state (file_path, last_offset,"
                     " last_scanned, lines_processed) VALUES (?,0,0,0)", (f,))
    conn.commit()
    conn.close()


def scan(work):
    import db
    import scanner
    conn = db.get_conn()
    scanner.scan_lifecycle_events(conn)
    conn.close()


def dump(work):
    """Every row, ordered, so a caller can diff two scans byte for byte."""
    import db
    conn = db.get_conn()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(sessions)")]
    rows = conn.execute(
        "SELECT * FROM sessions ORDER BY source_path, timestamp").fetchall()
    out = [{c: r[c] for c in cols} for r in rows]
    conn.close()
    print(json.dumps(out, sort_keys=True, default=str))


if __name__ == "__main__":
    work, action = sys.argv[1], sys.argv[2]
    if action == "build":
        build(work, with_request_id="--no-request-id" not in sys.argv)
    elif action == "scan":
        scan(work)
    elif action == "dump":
        dump(work)
    else:
        raise SystemExit("unknown action %r" % action)

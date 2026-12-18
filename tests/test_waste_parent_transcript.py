"""F5 -- waste detection must not drop a parent that spawned a sub-agent.

THE DEFECT. waste_patterns.detect_all() walks one transcript FILE at a time,
then decided "is this a sub-agent?" with

    SELECT ..., MAX(is_subagent) AS is_sub ... FROM sessions WHERE session_id = ?

Sub-agent JSONL files carry the PARENT's UUID in their sessionId field, so a
parent and its sub-agents share one session_id and are told apart only by
source_path (see tests/test_identity_attribution.py). MAX(is_subagent) over the
whole session_id is therefore 1 for the PARENT transcript too, and the parent
was skipped: no floundering or repeated_reads finding could ever be written for
a session that delegated anything. Same reader-collapse class as F2.

The same unqualified lookup also summed the sub-agents' cost into the figure
the parent's redundant calls are a fraction of. That was unreachable while the
parent was skipped; it would have become a live over-attribution the moment the
skip was repaired alone, so both are pinned here.

THE FIX reads the rows of the transcript being walked: (session_id,
source_path).

Isolation: every detection run is a subprocess with BURNCTL_DB set explicitly
to a disposable file under the test's own temp directory, and HOME pointed
there too, so no real database or transcript is reachable. The subprocess
asserts db.DB_PATH is that file before it writes anything.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
PER_FILE = ("floundering", "repeated_reads")

# Runs in the child. argv[1] is a JSON list of session rows to insert:
# [source_path, is_subagent, cost_usd]. argv[2] is a JSON list of scan_state
# file paths. Prints waste_events as JSON.
_CHILD = r"""
import json, os, sys, time
import db
assert db.DB_PATH == os.environ["BURNCTL_DB"], (db.DB_PATH, os.environ["BURNCTL_DB"])
import waste_patterns
rows, files = json.loads(sys.argv[1]), json.loads(sys.argv[2])
db.init_db()
conn = db.get_conn()
now = int(time.time())
for i, (src, is_sub, cost) in enumerate(rows):
    conn.execute(
        "INSERT INTO sessions (session_id, timestamp, project, account, model,"
        " input_tokens, output_tokens, cost_usd, source_path, is_subagent,"
        " request_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sys.argv[3], now - 3600 + i, "demo", "max", "claude-opus", 10, 100,
         cost, src, is_sub, "req-%d" % i))
for f in files:
    conn.execute("INSERT OR REPLACE INTO scan_state (file_path, last_offset,"
                 " last_scanned, lines_processed) VALUES (?,0,?,0)", (f, now))
conn.commit()
waste_patterns.detect_all(conn)
out = [dict(r) for r in conn.execute(
    "SELECT session_id, pattern_type, turn_count, token_cost, detail_json"
    " FROM waste_events ORDER BY pattern_type")]
conn.close()
print(json.dumps(out))
"""


def _tool_line(name, inp):
    return {
        "type": "assistant",
        "sessionId": SID,
        "timestamp": "2026-12-01T00:00:00.000Z",
        "message": {
            "role": "assistant",
            "model": "claude-opus-4-20250514",
            "usage": {"input_tokens": 10, "output_tokens": 100},
            "content": [{"type": "tool_use", "name": name, "input": inp}],
        },
    }


def _write_transcript(path, calls):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        for name, inp in calls:
            fh.write(json.dumps(_tool_line(name, inp)) + "\n")


# 6 calls, 3 of them the same Read: 2 redundant re-reads -> waste = cost * 2/6.
WASTEFUL = ([("Read", {"file_path": "/src/a.py"})] * 3
            + [("Bash", {"command": "ls"}),
               ("Grep", {"pattern": "x"}),
               ("Edit", {"file_path": "/src/a.py"})])
# 5 identical Reads of another file -- a finding only if a sub-agent transcript
# is (wrongly) analysed.
SUB_WASTEFUL = [("Read", {"file_path": "/src/b.py"})] * 5
CLEAN = [("Bash", {"command": "ls"}), ("Grep", {"pattern": "x"})]


class _Sandbox(unittest.TestCase):

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="f5-waste-")
        os.chmod(self.work, 0o700)
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.dbfile = os.path.join(self.work, "usage.db")
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(self.work, "home"),
            "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
            "BURNCTL_DB": self.dbfile,          # explicit, always
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        os.makedirs(self.env["HOME"], exist_ok=True)
        proj = os.path.join(self.work, "projects", "demo")
        self.parent_file = os.path.join(proj, SID + ".jsonl")
        self.sub_file = os.path.join(proj, SID, "subagents", "agent-abc123.jsonl")

    def detect(self, rows, files):
        """Insert `rows`, register `files`, run detect_all; return the
        per-file findings as {pattern_type: row}."""
        r = subprocess.run(
            [sys.executable, "-c", _CHILD, json.dumps(rows), json.dumps(files), SID],
            cwd=REPO, env=self.env, capture_output=True, text=True,
            timeout=180, stdin=subprocess.DEVNULL)
        self.assertEqual(0, r.returncode, f"detect_all child failed:\n{r.stderr}")
        self.assertTrue(os.path.exists(self.dbfile))
        events = json.loads(r.stdout.strip().splitlines()[-1])
        return {e["pattern_type"]: e for e in events
                if e["pattern_type"] in PER_FILE}

    def assertParentFinding(self, found, cost):
        self.assertIn("repeated_reads", found,
                      "the parent transcript re-reads a.py 3 times")
        ev = found["repeated_reads"]
        self.assertEqual(SID, ev["session_id"])
        detail = json.loads(ev["detail_json"])
        self.assertEqual([{"path": "a.py", "reads": 3}], detail["files"])
        self.assertAlmostEqual(cost * 2 / 6, ev["token_cost"], places=6)
        self.assertEqual(2, ev["turn_count"])


class ParentWithSubagent(_Sandbox):

    def setUp(self):
        super().setUp()
        _write_transcript(self.parent_file, WASTEFUL)
        _write_transcript(self.sub_file, SUB_WASTEFUL)
        # parent: 2 rows, $3 each. sub-agent: 2 rows, $5 each. The whole
        # session_id stays under the $20 floor of the spend-without-output
        # rule, so no second finding triggers the overlap cap and rescales
        # the number asserted below.
        self.rows = [[self.parent_file, 0, 3.0], [self.parent_file, 0, 3.0],
                     [self.sub_file, 1, 5.0], [self.sub_file, 1, 5.0]]

    def test_parent_that_spawned_a_subagent_is_not_skipped(self):
        found = self.detect(self.rows, [self.parent_file, self.sub_file])
        self.assertIn(
            "repeated_reads", found,
            "a parent session that spawned a sub-agent was skipped by waste "
            "detection: its own transcript re-reads one file 3 times")

    def test_parent_waste_is_a_fraction_of_the_parents_own_cost(self):
        found = self.detect(self.rows, [self.parent_file, self.sub_file])
        # $6 of parent spend, not the $16 the shared session_id sums to.
        self.assertParentFinding(found, cost=6.0)

    def test_subagent_transcript_is_still_not_analysed(self):
        found = self.detect(self.rows, [self.parent_file, self.sub_file])
        for ev in found.values():
            self.assertNotIn("b.py", ev["detail_json"],
                             "b.py is read only by the sub-agent transcript")


class SubagentOnlyWaste(_Sandbox):

    def test_waste_inside_a_subagent_produces_no_per_file_finding(self):
        """The existing rule -- a sub-agent transcript is not analysed -- must
        survive the fix. Here only the sub-agent is wasteful."""
        _write_transcript(self.parent_file, CLEAN)
        _write_transcript(self.sub_file, SUB_WASTEFUL)
        rows = [[self.parent_file, 0, 3.0], [self.sub_file, 1, 5.0]]
        found = self.detect(rows, [self.parent_file, self.sub_file])
        self.assertEqual({}, found)


class SessionsWithoutSubagents(_Sandbox):
    """Controls: these pass before and after the fix, and must keep passing."""

    def test_lone_session_is_detected_with_the_same_numbers(self):
        _write_transcript(self.parent_file, WASTEFUL)
        rows = [[self.parent_file, 0, 3.0], [self.parent_file, 0, 3.0]]
        self.assertParentFinding(self.detect(rows, [self.parent_file]), cost=6.0)

    def test_rows_with_no_source_path_are_still_detected(self):
        """Rows written before source_path was recorded carry '' there. They
        match no transcript by path, so they must fall back to the session_id
        rather than vanish from waste detection."""
        _write_transcript(self.parent_file, WASTEFUL)
        rows = [["", 0, 3.0], [None, 0, 3.0]]
        self.assertParentFinding(self.detect(rows, [self.parent_file]), cost=6.0)


if __name__ == "__main__":
    unittest.main()

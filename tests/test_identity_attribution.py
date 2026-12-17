"""F2 -- per-transcript identity and attribution.

THE DEFECT. scanner.scan_lifecycle_events() walks one transcript FILE at a
time, computes that file's tool counts, and then wrote them with
`UPDATE sessions SET ... WHERE session_id = ?`. Sub-agent JSONL files carry the
PARENT session's UUID in their own sessionId field (scanner.py:437-475 -- that
is Claude Code's format, not a scanner bug), so a parent and every sub-agent
under it share one session_id and are told apart ONLY by source_path. The
unqualified UPDATE therefore wrote each file's counts over all of its
siblings', and whichever file the loop reached last won.

Measured in the stored data before the fix: of 16 session_ids spanning more
than one transcript, 16 -- every single one -- had collapsed to ONE
tool_call_count, and 0 kept per-transcript values. 7,184 of 12,847 rows sit in
those session_ids.

The prompt-quality path had the same shape plus a second fault: it read
`SELECT is_subagent, source_path ... WHERE session_id = ? LIMIT 1`, so it
judged "is this a sub-agent?" from an ARBITRARY row among the parent and its
children, then wrote one answer across all of them.

A LIMIT ON THIS FIX, measured and not fixed here: 1,786 rows live in
`agent-*.jsonl` transcripts, but only the 1,711 under a `/subagents/` directory
are flagged is_subagent=1. Six transcripts / 75 rows sit directly under
`ssh-<uuid>/` and are flagged 0, so they are invisible to every
`WHERE is_subagent=1` consumer and get no prompt_quality even after this fix.
That is _parse_subagent_info's `/subagents/` predicate, pre-existing and
untouched here.

WHAT IS NOT A DEFECT, and must not be "fixed": one session_id carrying both
is_subagent 0 and 1. That is the correct and unavoidable consequence of the
shared-UUID format. The guard below pins the real invariant -- no single
(session_id, source_path) PAIR may carry both -- which holds in the production
copy today (0 violations) and must keep holding.

Isolation: every scan runs in a subprocess with BURNCTL_DB set explicitly to a
disposable file under the test's own temp directory. cli.py:1037 is deliberately
untouched: it already qualifies by source_path.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRIVER = os.path.join(REPO, "tests", "_f2_scan_driver.py")
PARENT_SID = "11111111-2222-3333-4444-555555555555"


class _Sandbox(unittest.TestCase):
    """A disposable database and transcript tree, per test."""

    def setUp(self):
        self.work = tempfile.mkdtemp(prefix="f2-ident-")
        os.chmod(self.work, 0o700)
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.dbfile = os.path.join(self.work, "usage.db")
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.path.join(self.work, "home"),
            "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
            "BURNCTL_DB": self.dbfile,          # explicit, always
        }
        os.makedirs(self.env["HOME"], exist_ok=True)

    def driver(self, *args):
        r = subprocess.run([sys.executable, DRIVER, self.work, *args],
                           cwd=REPO, env=self.env, capture_output=True,
                           text=True, timeout=180, stdin=subprocess.DEVNULL)
        self.assertEqual(0, r.returncode, f"driver {args} failed:\n{r.stderr}")
        # the sandbox DB must be the one that was touched
        self.assertTrue(os.path.exists(self.dbfile))
        return r.stdout

    def rows(self):
        con = sqlite3.connect(f"file:{self.dbfile}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return {r["source_path"]: dict(r) for r in con.execute(
                "SELECT * FROM sessions ORDER BY source_path")}
        finally:
            con.close()

    def parent_and_sub(self):
        """The parent row and the FIRST sub-agent row (agent-abc123, 7 tools)."""
        rs = self.rows()
        parent = [v for k, v in rs.items() if "/subagents/" not in k]
        sub = [v for k, v in rs.items() if "agent-abc123" in k]
        self.assertEqual(1, len(parent), f"expected 1 parent row, got {rs.keys()}")
        self.assertEqual(1, len(sub), f"expected 1 agent-abc123 row, got {rs.keys()}")
        return parent[0], sub[0]


class ToolCountsStayPerTranscript(_Sandbox):

    def test_parent_and_subagent_keep_their_own_tool_counts(self):
        self.driver("build")
        self.driver("scan")
        parent, sub = self.parent_and_sub()
        self.assertEqual(3, parent["tool_call_count"],
                         "the parent transcript has 3 tool_use blocks")
        self.assertEqual(7, sub["tool_call_count"],
                         "the sub-agent transcript has 7 tool_use blocks")
        self.assertEqual(3, parent["bash_count"])
        self.assertEqual(7, sub["read_count"])
        self.assertEqual(100, parent["max_output_tokens"])
        self.assertEqual(900, sub["max_output_tokens"])

    def test_the_is_subagent_flag_survives_the_scan(self):
        self.driver("build")
        self.driver("scan")
        parent, sub = self.parent_and_sub()
        self.assertEqual(0, parent["is_subagent"])
        self.assertEqual(1, sub["is_subagent"])

    def test_counts_stay_per_transcript_with_no_request_id(self):
        """The 35,636 historical rows that carry no request_id.

        For those the ONLY identity is the composite, so the repair may not
        depend on request_id being present.
        """
        self.driver("build", "--no-request-id")
        self.driver("scan")
        parent, sub = self.parent_and_sub()
        self.assertEqual("", parent["request_id"])
        self.assertEqual("", sub["request_id"])
        self.assertEqual(3, parent["tool_call_count"])
        self.assertEqual(7, sub["tool_call_count"])


class ConsumersDoNotCollapseSiblings(_Sandbox):
    """The other half of the defect: the READERS.

    analyzer.subagent_intelligence() did
    `SELECT MAX(tool_call_count) ... GROUP BY session_id` while summing
    cost over every row. While the writer was broken that MAX() was a
    harmless no-op -- every sibling carried the same wrong value, so the
    max WAS the value. Repairing the writer makes the siblings genuinely
    different, and MAX() then reports the single largest agent as if it
    were the group.

    Measured on a repaired copy of the production database: across the 9
    sub-agent session_ids that span more than one transcript, the report
    showed 640 tool calls where the truth is 1,764. One session with 11
    sub-agents reported 110 against a true 679, while summing all 11
    agents' cost into the same row -- $65.54 of spend described by one
    agent's tool count.

    Fixture: one parent (3 Bash) and two sub-agents (7 Read, 2 Grep) under
    one session_id. A collapsing reader says 7; the truth is 9.
    """

    def test_subagent_intelligence_sums_siblings_instead_of_maxing(self):
        self.driver("build")
        self.driver("scan")
        out = subprocess.run(
            [sys.executable, "-c",
             "import json, db, analyzer;"
             "conn = db.get_conn();"
             "print(json.dumps(analyzer.subagent_intelligence(conn), default=str))"],
            cwd=REPO, env=self.env, capture_output=True, text=True,
            timeout=180, stdin=subprocess.DEVNULL)
        self.assertEqual(0, out.returncode, out.stderr)
        data = json.loads(out.stdout.strip().splitlines()[-1])
        # shape: {project: {..., "top_sessions": [{session_id (truncated), ...}]}}
        top = data["demo"]["top_sessions"]
        row = next((r for r in top if PARENT_SID.startswith(r["session_id"])), None)
        self.assertIsNotNone(row, f"no row for the fixture session: {data}")
        self.assertEqual(9, row["tool_call_count"],
                         "two sub-agents made 7 and 2 tool calls; the session "
                         "total is 9, not the larger sibling's 7")
        # One sub-agent SESSION (both agents share the parent UUID), whose
        # totals now sum both transcripts: 2 turn rows and both costs.
        self.assertEqual(2, row["turns"],
                         "one turn row per sub-agent transcript")
        self.assertAlmostEqual(2.0, row["cost_usd"], places=6,
                               msg="both sub-agents' cost belongs to the session")
        self.assertEqual(1, data["demo"]["mechanical_count"] +
                            data["demo"]["reasoning_count"] +
                            data["demo"]["mixed_count"],
                         "a per-session report groups both agents into one row")


class PromptQualityStaysPerTranscript(_Sandbox):

    def test_prompt_quality_is_not_written_onto_the_parent(self):
        """Only the sub-agent row may carry a prompt_quality verdict.

        compute_prompt_quality_for_session() returns None for a non-sub-agent,
        so a parent carrying one can only have got it from its child.
        """
        self.driver("build")
        self.driver("scan")
        parent, sub = self.parent_and_sub()
        self.assertIsNone(parent["prompt_quality"],
                          "a parent row must not inherit its sub-agent's "
                          f"prompt_quality (got {parent['prompt_quality']!r})")
        # The other half of the same fault, and the one that actually bit: the
        # "is this a sub-agent?" question was answered from `WHERE session_id=?
        # LIMIT 1`, an ARBITRARY row among the parent and its children. With the
        # parent first, the answer was "no" and the real sub-agent was skipped
        # entirely -- so it never got a verdict at all.
        self.assertIsNotNone(sub["prompt_quality"],
                             "the sub-agent row must get its own prompt_quality "
                             "verdict, not be skipped because a sibling row was "
                             "inspected instead")


class GuardInvariant(_Sandbox):
    """Runnable against ANY database, including a production copy."""

    GUARD = ("SELECT COUNT(*) FROM (SELECT session_id, source_path "
             "FROM sessions GROUP BY session_id, source_path "
             "HAVING COUNT(DISTINCT is_subagent) > 1)")

    def test_no_pair_carries_two_is_subagent_values(self):
        self.driver("build")
        self.driver("scan")
        con = sqlite3.connect(f"file:{self.dbfile}?mode=ro", uri=True)
        try:
            self.assertEqual(0, con.execute(self.GUARD).fetchone()[0])
        finally:
            con.close()

    def test_the_guard_query_can_actually_fail(self):
        """Prove the guard is not tautological.

        On the ordinary fixture the violating condition is structurally
        unreachable -- is_subagent is set once per row at INSERT
        (db.insert_session, from scanner.py's per-file value) and the only
        UPDATE of it, cli.py's reconcile path, is already qualified by
        source_path; so no path can make two rows of one transcript disagree,
        and the two rows
        already differ by source_path -- so a green guard there proves nothing.
        Here a violating pair is inserted deliberately: the guard MUST go red,
        otherwise it is decoration.
        """
        self.driver("build")
        self.driver("scan")
        con = sqlite3.connect(self.dbfile)
        try:
            dup = con.execute(
                "SELECT source_path FROM sessions WHERE is_subagent=1 LIMIT 1"
            ).fetchone()[0]
            con.execute(
                "INSERT INTO sessions (session_id, timestamp, project, account,"
                " model, input_tokens, output_tokens, cost_usd, source_path,"
                " is_subagent, request_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (PARENT_SID, 1762009999, "demo", "max", "claude-opus",
                 1, 1, 0.0, dup, 0, "req-violator"))
            con.commit()
            self.assertEqual(1, con.execute(self.GUARD).fetchone()[0],
                             "the guard must detect a (session_id, source_path) "
                             "pair carrying two is_subagent values")
        finally:
            con.close()

    def test_sharing_a_session_id_across_roles_is_legal(self):
        """The counter-invariant, pinned so nobody 'fixes' it CARELESSLY.

        One session_id carrying both is_subagent 0 and 1 is CORRECT as the
        schema stands: Claude Code writes the parent's UUID into sub-agent
        transcripts, so the roles necessarily share an id and are told apart by
        source_path.

        A correction to an earlier, overstated claim. Driving this count to 0 is
        NOT inherently impossible; it is only impossible by the obvious routes.
        Flipping flags or merging parent rows with child rows would destroy the
        distinction. But RE-KEYING sub-agent rows onto a per-transcript identity
        -- the agent-<hash> that scanner.py:437-480 names as the true sub-agent
        identifier, e.g. session_id = '<parent-uuid>:<agent-hash>' with
        parent_session_id holding the parent -- would drive it to 0, lose
        nothing, and make the distinction STRONGER. Today parent_session_id
        carries no information at all: it equals session_id on all 1,711
        sub-agent rows. UNIQUE(session_id, timestamp, model) and the partial
        unique index on (session_id, request_id) both survive such a re-keying.

        Why it is out of scope here and not attempted: session_id is a
        cross-table identity (sessions 12,847 rows, lifecycle_events 220,
        waste_events 20, plus compliance_events and mcp_warnings), so re-keying
        is a migration, not a scanner fix. This test therefore pins the
        invariant as it stands and must be REVISITED, not cited as proof that
        the shared id is unfixable, if that migration is ever authorized.
        """
        self.driver("build")
        self.driver("scan")
        con = sqlite3.connect(f"file:{self.dbfile}?mode=ro", uri=True)
        try:
            n = con.execute(
                "SELECT COUNT(*) FROM (SELECT session_id FROM sessions "
                "GROUP BY session_id HAVING COUNT(DISTINCT is_subagent) > 1)"
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(1, n, "the fixture's one shared session_id must still "
                              "span both roles after the scan")


class RescanIsIdempotent(_Sandbox):

    def test_a_second_scan_changes_no_row(self):
        self.driver("build")
        self.driver("scan")
        first = json.loads(self.driver("dump"))
        self.driver("scan")
        second = json.loads(self.driver("dump"))
        self.assertEqual(first, second,
                         "a re-scan of unchanged transcripts must change nothing")

    def test_a_third_scan_also_changes_no_row(self):
        self.driver("build")
        for _ in range(3):
            self.driver("scan")
        a = json.loads(self.driver("dump"))
        self.driver("scan")
        self.assertEqual(a, json.loads(self.driver("dump")))


if __name__ == "__main__":
    unittest.main()

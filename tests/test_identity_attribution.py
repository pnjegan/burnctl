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
        rs = self.rows()
        parent = [v for k, v in rs.items() if "/subagents/" not in k]
        sub = [v for k, v in rs.items() if "/subagents/" in k]
        self.assertEqual(1, len(parent), f"expected 1 parent row, got {rs.keys()}")
        self.assertEqual(1, len(sub), f"expected 1 subagent row, got {rs.keys()}")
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

    def test_sharing_a_session_id_across_roles_is_legal(self):
        """The counter-invariant, pinned so nobody 'fixes' it.

        One session_id carrying both is_subagent 0 and 1 is CORRECT: Claude Code
        writes the parent's UUID into sub-agent transcripts. A test demanding
        zero such session_ids would demand that the parent/sub-agent
        distinction be destroyed.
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

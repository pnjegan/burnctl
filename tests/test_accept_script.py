"""Contract test for scripts/accept.sh -- the one accept command.

What this pins: the verdict contract. One final line, ACCEPT or
``REJECT: <step> (exit N)``; a non-zero exit on REJECT; the four gates in the
documented order; and a failure in ANY gate stopping the run there rather than
being overwritten by a later step's status. That last point is the reason the
script reads each step's own ``$?`` instead of piping steps into tee -- a bug
of that shape would show up here as a REJECT run exiting 0.

How a failure is forced: by putting stub ``python3`` / ``npm`` executables
earlier on PATH. The script offers no override env var or flag on purpose (a
gate whose test runner can be swapped out is a formality), so the test takes
the one route that needs no cooperation from the script.

The cost of stubbing is that these tests never run the real gates -- so
``test_source_runs_the_real_gates`` asserts the commands in the script are the
real ones, which is what keeps the stubbed verdict tests honest. The real run
is a human/CI step (``bash scripts/accept.sh``), not a test: step 1 is this
whole suite, so running it from inside the suite would recurse.

Stdlib only; unittest (matches the repo's other suites).
"""
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCEPT = os.path.join(REPO, "scripts", "accept.sh")

# The gates, in the order accept.sh must run them. Index = which python3 call.
PYTEST_STEPS = ["full test suite", "fresh-environment harness",
                "tarball guard tests"]
NPM_STEP = "npm pack --dry-run"


def _write_stubs(d, counter, fail_on_pytest_call, fail_npm):
    """A stub python3 that counts calls and fails on the Nth, and a stub npm."""
    py = os.path.join(d, "python3")
    with open(py, "w") as fh:
        fh.write(textwrap.dedent("""\
            #!/bin/sh
            n=$(cat "$STUB_COUNTER" 2>/dev/null || echo 0)
            n=$((n + 1))
            echo "$n" > "$STUB_COUNTER"
            if [ "$n" = "$STUB_FAIL_ON_CALL" ]; then exit 7; fi
            exit 0
            """))
    os.chmod(py, 0o755)

    npm = os.path.join(d, "npm")
    with open(npm, "w") as fh:
        fh.write(textwrap.dedent("""\
            #!/bin/sh
            if [ "$STUB_FAIL_NPM" = "1" ]; then exit 9; fi
            exit 0
            """))
    os.chmod(npm, 0o755)

    env = dict(os.environ)
    env["PATH"] = d + os.pathsep + env.get("PATH", "")
    env["STUB_COUNTER"] = counter
    env["STUB_FAIL_ON_CALL"] = str(fail_on_pytest_call or 0)
    env["STUB_FAIL_NPM"] = "1" if fail_npm else "0"
    return env


class _AcceptRun:
    def __init__(self, fail_on_pytest_call=None, fail_npm=False, cwd=None):
        self.fail_on_pytest_call = fail_on_pytest_call
        self.fail_npm = fail_npm
        self.cwd = cwd

    def __enter__(self):
        self.d = tempfile.mkdtemp(prefix="accept-stub-")
        counter = os.path.join(self.d, "calls")
        env = _write_stubs(self.d, counter, self.fail_on_pytest_call,
                           self.fail_npm)
        self.proc = subprocess.run(
            ["bash", ACCEPT], cwd=self.cwd or self.d, env=env,
            capture_output=True, text=True, timeout=120,
        )
        try:
            with open(counter) as fh:
                self.pytest_calls = int(fh.read().strip() or 0)
        except OSError:
            self.pytest_calls = 0
        return self

    def __exit__(self, *exc):
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)
        return False

    @property
    def out(self):
        return self.proc.stdout

    @property
    def verdict(self):
        """The last non-empty stdout line -- the contract says it is the one."""
        lines = [ln for ln in self.proc.stdout.splitlines() if ln.strip()]
        return lines[-1] if lines else ""


class TestAcceptVerdict(unittest.TestCase):

    def test_all_steps_pass_prints_accept_and_exits_zero(self):
        with _AcceptRun() as r:
            self.assertEqual(r.verdict, "ACCEPT",
                             f"stdout was:\n{r.out}\nstderr:\n{r.proc.stderr}")
            self.assertEqual(r.proc.returncode, 0)
            self.assertNotIn("REJECT", r.out)
            self.assertEqual(r.pytest_calls, len(PYTEST_STEPS),
                             "accept.sh must run exactly the three pytest gates")

    def test_steps_run_in_the_documented_order(self):
        with _AcceptRun() as r:
            seen = re.findall(r"^==> (.+)$", r.out, re.M)
        self.assertEqual(seen, PYTEST_STEPS + [NPM_STEP])

    def test_forced_failure_in_any_pytest_step_rejects(self):
        for i, name in enumerate(PYTEST_STEPS, start=1):
            with self.subTest(step=name):
                with _AcceptRun(fail_on_pytest_call=i) as r:
                    self.assertEqual(r.verdict, f"REJECT: {name} (exit 7)",
                                     f"stdout was:\n{r.out}")
                    self.assertNotEqual(
                        r.proc.returncode, 0,
                        "a REJECT must exit non-zero -- a run that names a "
                        "failing step and still exits 0 is worse than no gate")
                    self.assertNotIn("ACCEPT", r.out)
                    # Stopped AT the failure: no later gate ran.
                    self.assertEqual(
                        r.pytest_calls, i,
                        f"step {i} failed but {r.pytest_calls} pytest gates ran")

    def test_forced_failure_in_the_npm_step_rejects(self):
        with _AcceptRun(fail_npm=True) as r:
            self.assertEqual(r.verdict, f"REJECT: {NPM_STEP} (exit 9)",
                             f"stdout was:\n{r.out}")
            self.assertNotEqual(r.proc.returncode, 0)
            self.assertNotIn("ACCEPT", r.out)
            # The failure is the LAST step: an implementation that reported a
            # pipeline's status, or exited on the echo, would pass everything
            # above and still return 0 here.
            self.assertEqual(r.pytest_calls, len(PYTEST_STEPS))

    def test_verdict_is_the_only_verdict_line(self):
        with _AcceptRun(fail_on_pytest_call=2) as r:
            verdicts = [ln for ln in r.out.splitlines()
                        if ln.startswith(("ACCEPT", "REJECT"))]
        self.assertEqual(len(verdicts), 1, f"stdout was:\n{r.out}")

    def test_runs_the_same_from_any_directory(self):
        with _AcceptRun(cwd="/") as r:
            self.assertEqual(r.verdict, "ACCEPT", f"stdout was:\n{r.out}")
            self.assertEqual(r.proc.returncode, 0)
            self.assertEqual(r.pytest_calls, len(PYTEST_STEPS))


class TestAcceptSource(unittest.TestCase):
    """Keeps the stubbed tests above honest about what really runs."""

    def setUp(self):
        with open(ACCEPT) as fh:
            self.src = fh.read()
        # Only the executable body: the header comment names these commands too.
        self.body = "\n".join(ln for ln in self.src.splitlines()
                              if not ln.lstrip().startswith("#"))

    def test_source_runs_the_real_gates(self):
        for fragment in (
            "python3 -m pytest tests/ -q",
            "python3 -m pytest tests/test_fresh_env_commands.py -q",
            "tests/test_tarball_no_maintainer_names.py",
            "tests/test_project_map_parity.py",
            "npm pack --dry-run",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(
                    fragment, self.body,
                    "the stubbed verdict tests only prove the script's "
                    "control flow; this asserts the commands it controls are "
                    "the real gates")

    def test_steps_are_not_piped(self):
        """A step piped into tee/grep would report the pipeline's status."""
        for ln in self.body.splitlines():
            if ln.lstrip().startswith("step ") or "-m pytest" in ln or "npm pack" in ln:
                with self.subTest(line=ln.strip()):
                    self.assertNotIn("|", ln)

    def test_does_not_use_set_e(self):
        """`set -e` would abort before the failing step could be named."""
        self.assertNotIn("set -e", self.body)
        self.assertIn("set -uo pipefail", self.body)

    def test_offers_no_command_override(self):
        """No env var or flag may swap out a gate's command."""
        for ln in self.body.splitlines():
            if "-m pytest" in ln or "npm pack" in ln:
                with self.subTest(line=ln.strip()):
                    self.assertNotIn("$", ln,
                                     "a gate command must not be built from a "
                                     "variable -- that is a bypass seam")


if __name__ == "__main__":
    unittest.main()

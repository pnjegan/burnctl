#!/usr/bin/env bash
#
# accept.sh -- the one command that answers "is this safe to hand over?".
#
# Runs four gates in order and stops at the first failure, because the later
# gates are only meaningful once the earlier ones hold:
#
#   1. full test suite            -- the code works
#   2. fresh-environment harness  -- it works for someone who just installed it
#   3. tarball guard tests        -- nothing private goes out with it
#   4. npm pack --dry-run         -- npm itself can build the tarball
#
# Steps 2 and 3 are subsets of step 1 and so run twice. That is deliberate:
# this script's output is read as a record of which gates were checked, and a
# gate that is only implied by another is one a future reader has to re-derive.
# The cost is seconds on a run that already takes minutes.
#
# Prints exactly one verdict line last:
#     ACCEPT
#     REJECT: <step> (exit N)
#
# Exit status is 0 on ACCEPT and non-zero on REJECT. Each step runs as a bare
# command -- never piped into tee/grep -- so the status read is the step's own
# and not a pipeline's last element. `set -e` is deliberately NOT used: this
# script must survive a step's failure long enough to name it.
#
# Cwd-proof: the repo root comes from this script's location, not the caller's.
#
# There is deliberately no way to substitute the commands below. An env var or
# flag that swapped out the test runner would turn this gate into a formality.
# tests/test_accept_script.py forces a failure by putting stub executables
# earlier on PATH, which needs no cooperation from this script.
set -uo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

reject() {
  printf 'REJECT: %s (exit %d)\n' "$1" "$2"
  exit 1
}

step() {
  local name="$1"; shift
  printf '\n==> %s\n' "$name"
  "$@"
  local rc=$?
  [ "$rc" -eq 0 ] || reject "$name" "$rc"
}

printf 'accept: %s\n' "$REPO"

step "full test suite" \
  python3 -m pytest tests/ -q

step "fresh-environment harness" \
  python3 -m pytest tests/test_fresh_env_commands.py -q

step "tarball guard tests" \
  python3 -m pytest tests/test_tarball_no_maintainer_names.py \
                    tests/test_project_map_parity.py -q

step "npm pack --dry-run" \
  npm pack --dry-run

printf '\nACCEPT\n'
exit 0

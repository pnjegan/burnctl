#!/usr/bin/env bash
#
# check.sh -- the one command that answers "is this repo healthy?".
#
# Runs the full test suite and exits with the suite's own status, so it can be
# used as a gate (`bash scripts/check.sh && ...`) without reading its output.
#
# Cwd-proof: the repo root is resolved from this script's own location, never
# from where it was called, so `bash /abs/path/to/scripts/check.sh` behaves
# identically from any directory.
#
# `exec` is deliberate: pytest's exit status becomes this script's exit status
# directly, with no shell layer in between that could swallow or rewrite it.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO"

echo "check: full test suite (repo: $REPO)"
exec python3 -m pytest tests/ -q

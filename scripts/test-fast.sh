#!/usr/bin/env bash
# Selective pytest run via pytest-testmon. Phase L.27.
#
# testmon tracks per-test source-file coverage and only re-runs tests
# whose covered source has changed since the last invocation. On a
# typical incremental edit (one source file changed) wall time drops
# from ~3min → ~5-30s. The first run after install or after a clean
# is full (no .testmondata yet), so don't be surprised by slowness on
# fresh checkouts.
#
# Cache file: ``.testmondata`` at repo root. Gitignored. Nuke if
# things get weird (testmon occasionally misses a dependency edge):
#   rm .testmondata && bash scripts/test-fast.sh
#
# Pass extra pytest args after --:
#   bash scripts/test-fast.sh                       # all changed
#   bash scripts/test-fast.sh -- -k crypto          # filter
#   bash scripts/test-fast.sh -- tests/unit/risk/   # path-narrowed
#
# CI does NOT use this — main always runs the full suite via the
# sharded matrix in ci.yml. testmon is a local-iteration accelerator.

set -euo pipefail

# Anything before -- gets passed to pytest as base args; everything
# after goes through too. Default to a quiet run with parallelism.
default_args=(--testmon -q -n 2 -m 'not integration')

if [[ ${1:-} == "--" ]]; then
  shift
  exec uv run pytest "${default_args[@]}" "$@"
fi

exec uv run pytest "${default_args[@]}" "$@"

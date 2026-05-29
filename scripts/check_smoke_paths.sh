#!/usr/bin/env bash
# DEP-2 (audit 2026-05-29): verify every smoke-test path referenced by the
# deploy scripts resolves to a real file/dir.
#
# Background: deploy/post-receive's smoke step referenced
# tests/unit/execution/test_executor.py, which never existed (the real
# file is test_trade_executor.py). pytest returns exit 4 on a missing
# path, so the smoke block `rm -rf`'d the release and failed EVERY deploy
# — undetected for 2+ months because that deploy path is dormant. This
# lint reds the PR the moment a smoke path stops resolving, instead of
# bricking a deploy.
#
# Run from CI workflow-lint and (optionally) pre-commit.
set -uo pipefail

repo_root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo_root"

fail=0
# Scripts that hardcode pytest smoke-test paths.
for src in scripts/deploy-local.sh deploy/post-receive; do
    [ -f "$src" ] || continue
    # Extract whitespace-separated tokens that look like test paths.
    while IFS= read -r p; do
        [ -n "$p" ] || continue
        if [ ! -e "$p" ]; then
            echo "check-smoke-paths: $src references missing path: $p" >&2
            fail=1
        fi
    done < <(grep -oE 'tests/[A-Za-z0-9_./-]+' "$src" | sort -u)
done

if [ "$fail" -ne 0 ]; then
    echo "" >&2
    echo "check-smoke-paths: deploy smoke-test path(s) do not exist." >&2
    echo "Fix the path in the deploy script (a test was renamed/moved)." >&2
    exit 1
fi

echo "check-smoke-paths: all deploy smoke paths exist ✓"
exit 0

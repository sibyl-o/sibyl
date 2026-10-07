#!/usr/bin/env bash
# Auto-commit helper for GMK automation.
#
# Called by Claude routines or systemd services when they produce
# artifacts worth tracking in git. Uses a distinct git identity
# (sibyl-bot@gmk) so operator commits stay visually distinct in
# `git log --format="%an %s"`.
#
# Safety rails:
#   - Only commits paths passed as args (no `git add -A`).
#   - Refuses to commit secrets — checks staged diff for ALPACA_/PUBLIC_/
#     API_ patterns before committing.
#   - Refuses to push if HEAD is more than 10 commits ahead of origin
#     (suggests a mechanical loop burning through commits).
#   - Pull --rebase before push to keep history linear.
#
# Usage:
#   auto_commit.sh "commit message" path1 [path2 ...]
#
# Example:
#   auto_commit.sh "Automated: refit festina source weights per autofit" \
#       data/festina/source_weights.json

set -euo pipefail

if [ $# -lt 2 ]; then
    echo "Usage: auto_commit.sh <message> <path> [<path>...]" >&2
    exit 2
fi

MESSAGE="$1"
shift
PATHS=("$@")

# The repo it commits in. Overridable only so a test can run it in a sandbox.
cd "${SIBYL_AUTO_COMMIT_REPO:-/home/sibyl/sibyl}"

# Configure the bot identity (idempotent — no-op if already set).
if ! git config --local user.name >/dev/null 2>&1; then
    git config --local user.name "sibyl-bot"
    git config --local user.email "sibyl-bot@gmk.local"
fi

# Stage ONLY the specified paths.
git add -- "${PATHS[@]}"

# Secret-leak guard: scan the staged diff for API-key-shaped strings.
STAGED=$(git diff --staged --no-color)
# Drained, never `| grep -q` (#2492): grep -q exits at its first match, the producer
# then takes SIGPIPE (141), and under pipefail the pipeline reads FALSE on a large input.
# A staged diff over the pipe buffer with a key early read as "no secret", and it was
# committed and pushed.
if printf '%s\n' "$STAGED" | grep -E "(ALPACA|PUBLIC|POLYGON|FRED|UW|ANTHROPIC|OPENAI|GEMINI)_API_(KEY|SECRET|TOKEN)=[A-Za-z0-9]{20,}" >/dev/null ; then
    echo "[auto-commit] REFUSING: staged diff contains what looks like a secret." >&2
    echo "[auto-commit] paths: ${PATHS[*]}" >&2
    git reset HEAD -- "${PATHS[@]}"
    exit 3
fi

# Nothing to commit → silent success.
if git diff --staged --quiet; then
    echo "[auto-commit] no changes in ${PATHS[*]}"
    exit 0
fi

# Loop-detection guard: refuse if we'd push a >10-commit stack.
AHEAD=$(git rev-list --count origin/main..HEAD 2>/dev/null || echo 0)
if [ "$AHEAD" -ge 10 ]; then
    echo "[auto-commit] REFUSING: HEAD is $AHEAD commits ahead of origin/main." >&2
    echo "[auto-commit] That smells like a runaway loop. Operator should investigate." >&2
    git reset HEAD -- "${PATHS[@]}"
    exit 4
fi

# Commit with an [auto] prefix for grepability.
git commit -m "[auto] $MESSAGE" -m "Committed by sibyl-bot on $(hostname -s) at $(date -u +%FT%TZ)."

# Push. Pull --rebase first to keep history linear (any operator changes
# since last run rebase cleanly onto our auto-commits).
git pull --rebase --autostash origin main
git push origin main

echo "[auto-commit] pushed: $MESSAGE"

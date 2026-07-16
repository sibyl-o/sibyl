#!/usr/bin/env bash
# Tripwire: flag uncommitted TRACKED-file edits on this checkout (working-tree drift).
#
# On the gmk prod checkout a hand-edit to committed code that is never committed
# silently diverges prod from `main` and can sit unnoticed indefinitely (the
# 2026-07 trade_reviewer.py edit drifted uncommitted for ~4 days). gmk's existing
# guards catch a DIFFERENT drift class — stale daemons (code loaded != disk, via
# restart_stale_daemons.sh) and systemd unit drift — but nothing watched the working
# tree itself. This closes that gap.
#
# Untracked runtime artifacts (`??`) are EXPECTED on gmk (it gitignores runtime state)
# and are excluded via --untracked-files=no; only a tracked modification / staged /
# deleted change is real drift. Observe-only: never mutates git. Emits a distinctive
# WORKTREE_DRIFT_WATCH journal line and, if SLACK_WEBHOOK_URL is set, an alert (same
# channel + curl pattern as scripts/festina_ic_alert.sh). Always exits 0 (the alert,
# not a unit failure, is the signal).
set -uo pipefail

cd "$(git rev-parse --show-toplevel 2>/dev/null || echo .)" || exit 0

# Capture status; a FAILURE (not a git repo, locked index, IO error) must NOT be
# reported as "clean" (that would be a silent false-negative — the very gap this
# closes). --ignore-submodules=dirty is a no-op today (no submodules) but keeps a
# future dirty submodule from masquerading as a hand-edit.
if ! DRIFT="$(git status --porcelain --untracked-files=no --ignore-submodules=dirty 2>/dev/null)"; then
    echo "WORKTREE_DRIFT_WATCH: git status FAILED (not a repo / locked / IO error) — drift NOT checked" >&2
    exit 0
fi

if [[ -z "$DRIFT" ]]; then
    echo "WORKTREE_DRIFT_WATCH: clean — no uncommitted tracked-file changes"
    exit 0
fi

HOST="$(hostname -s 2>/dev/null || echo host)"
HEAD_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo '?')"
N="$(printf '%s\n' "$DRIFT" | grep -c .)"
echo "WORKTREE_DRIFT_WATCH: DRIFT on ${HOST} @ ${HEAD_SHA} — ${N} uncommitted tracked file(s):"
printf '%s\n' "$DRIFT"

if [[ -n "${SLACK_WEBHOOK_URL:-}" ]]; then
    MSG=":rotating_light: worktree drift on ${HOST} (${HEAD_SHA}): ${N} uncommitted tracked file(s) — prod code diverges from main. Commit them via a PR or discard:
\`\`\`
${DRIFT}
\`\`\`"
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$MSG")
    if [[ -z "$PAYLOAD" ]]; then
        echo "WORKTREE_DRIFT_WATCH: webhook skipped — payload build failed (python3?)" >&2
    else
        # Bounded timeouts so a hung/blackholed endpoint can't stall the oneshot;
        # suppress curl stderr (a TLS-failure URL can leak) and log only the status.
        HTTP=$(curl -sS --connect-timeout 10 --max-time 15 -o /dev/null -w '%{http_code}' \
            -X POST -H 'Content-type: application/json' \
            --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || echo "000")
        echo "WORKTREE_DRIFT_WATCH: webhook HTTP ${HTTP}"
    fi
fi

exit 0

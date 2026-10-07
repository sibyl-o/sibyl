#!/usr/bin/env bash
# Weekly Sibyl × OpenClaw pipeline audit (Mon 06:00 ET).
#
# Wraps `sibyl audit pipeline` and posts to Telegram only on
# block_deploy findings — warns + info go to the JSON report on disk +
# the lessons store. Phase A of the audit framework (~/.claude/plans/).
#
# Exit codes:
#   0  audit completed; no block_deploy
#   1  audit completed but block_deploy findings present (Telegram fired)
#   2  the audit runner itself failed (rare)

set -euo pipefail
export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=15-pipeline-audit
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$DATE.log"
cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source /home/sibyl/sibyl/scripts/lib/telegram_notify.sh 2>/dev/null || true

# Run the audit. --no-fail-on-block-deploy so the script keeps going to
# write the lesson + Telegram alert; we capture the count and exit code
# manually below.
set +e
.venv/bin/sibyl audit pipeline --no-fail-on-block-deploy 2>&1 | tee -a "$LOG"
audit_exit=$?
set -e

# Parse the most recent report file (audit_run_id is a uuid; pick newest).
# Drained, never `| head -1` (#2502): `ls -t` grows with every report (10,752 B for
# 192 on gmk, 2026-10-07), and past the 64 KiB pipe buffer head's early exit SIGPIPEs
# it; under `set -e` + pipefail that ended the routine before its block_deploy alert.
# Any listing failure clears REPORT (`|| REPORT=`, never `|| true`): ls can print the
# operands it did reach and still exit non-zero (a report deleted mid-glob, an unreadable
# match), and keeping that partial output would accept an OLDER report as this run's.
# An empty or failed listing reaches the "no report" branch below instead of exiting here.
REPORT=$(ls -t reports/audit/*.json 2>/dev/null | sed -n 1p) || REPORT=
if [ -z "$REPORT" ] || [ ! -f "$REPORT" ]; then
    echo "[$ROUTINE] $DATE: audit produced no report (exit=$audit_exit)" | tee -a "$LOG"
    exit 2
fi

BLOCK_DEPLOY=$(.venv/bin/python -c "
import json
d = json.load(open('$REPORT'))
print(d.get('totals', {}).get('block_deploy', 0))
")
WARN=$(.venv/bin/python -c "
import json
d = json.load(open('$REPORT'))
print(d.get('totals', {}).get('warn', 0))
")
OK=$(.venv/bin/python -c "
import json
d = json.load(open('$REPORT'))
print(d.get('totals', {}).get('ok', 0))
")

ROUTINE_SUMMARY="15-pipeline-audit $DATE: ok=$OK warn=$WARN block_deploy=$BLOCK_DEPLOY"
ROUTINE_DETAIL_JSON=$(jq -nc --arg date "$DATE" --argjson ok "$OK" --argjson warn "$WARN" \
    --argjson bd "$BLOCK_DEPLOY" --arg report "$REPORT" \
    '{date: $date, ok: $ok, warn: $warn, block_deploy: $bd, report_path: $report}')
LESSON_DOMAIN="meta"
LESSON_LINKS_JSON=$(jq -nc --arg report "$REPORT" '{report_path: $report}')
emit_lesson_routine_outcome

# Route NEW warn-level findings (those absent from the last run's baseline) to the
# Slack ops channel via `sibyl audit notify-warns`. The full warn set still lands in
# the lessons store + Synthesis page + dashboard; this adds a proactive ping for
# regressions that previously went unnoticed until someone went looking. Fail-open
# (`|| true`) — a channel hiccup must never fail the routine. --report pins it to the
# exact run parsed above (no `ls -t` stale-report race).
.venv/bin/sibyl audit notify-warns --report "$REPORT" 2>&1 | tee -a "$LOG" || true

# Only HARD-gate (Telegram + exit 1) on block_deploy. Warn-level findings are delivered
# by notify-warns above; they never block.
if [ "$BLOCK_DEPLOY" -gt 0 ]; then
    BODY=".venv/bin/python -c \"
import json
d = json.load(open('$REPORT'))
fs = [f for f in d.get('findings',[]) if not f.get('ok') and f.get('severity')=='block_deploy']
for f in fs[:5]:
    print(f\\\"- [{f['surface']}] {f['summary']}: {f['actual'][:140]}\\\")
\""
    DETAIL=$(eval "$BODY")
    if command -v telegram_notify >/dev/null 2>&1; then
        telegram_notify "Sibyl pipeline audit FAILED ($BLOCK_DEPLOY block_deploy)" \
            "$DETAIL"$'\n'$'\n'"Report: $REPORT" || true
    fi
    exit 1
fi

echo "[$ROUTINE] complete  ok=$OK warn=$WARN block_deploy=0"
exit 0

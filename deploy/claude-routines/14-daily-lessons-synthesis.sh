#!/usr/bin/env bash
# Daily lessons synthesizer (06:30 ET / 10:30 UTC).
#
# Tighter cadence than the Sun-only weekly synth in 13-: scans the last
# 24h of the lessons store and, when ≥3 high-signal rows accumulated,
# claude-cli synthesizes patterns + auto-enqueues at most 1 HYPOTHESIS
# ticket. Closes the feedback loop in 1 day instead of 7.
#
# The weekly synth in 13- still runs Sun for the broader cross-domain
# pass; this is the rapid-feedback complement.
#
# Schedule:  daily 06:30 America/Chicago via the same OnCalendar timer
# pattern other gmk routines use.

set -euo pipefail
export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=14-daily-lessons-synthesis
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$DATE.log"
cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# Decide whether to fire: count yesterday's lessons. Skip claude entirely
# when fewer than 3 rows accumulated — saves a turn the synthesizer would
# only have summarized as "quiet day, no themes".
N=$(.venv/bin/python - <<'PYEOF' 2>/dev/null || echo 0
from sibyl.learning.lessons import LessonsStore
print(len(LessonsStore().list_recent(days=1, limit=200)))
PYEOF
)
N=${N:-0}

if [ "$N" -lt 3 ]; then
    echo "[$ROUTINE] $DATE: only $N lessons in last 24h — below daily threshold (3); skipping" | tee -a "$LOG"
    ROUTINE_SUMMARY="14-daily-lessons-synthesis $DATE: skipped (n=$N)"
    ROUTINE_DETAIL_JSON=$(jq -nc --arg date "$DATE" --argjson n "$N" '{date: $date, lessons_24h: $n, action: "skip"}')
    LESSON_DOMAIN="meta"
    emit_lesson_routine_outcome
    exit 0
fi

echo "[$ROUTINE] $DATE: $N lessons in last 24h — running synthesis" | tee -a "$LOG"

# Reuse the existing synthesizer with a 1-day window + 1-hypothesis cap.
# Smaller cap than the weekly run (5) because a 24h cohort rarely supports
# more than one high-confidence theme, and we want the tournament queue
# to remain bounded.
if .venv/bin/python scripts/weekly_lessons_synthesis.py \
        --days 1 \
        --max-hypotheses 1 2>&1 | tee -a "$LOG"; then
    OUTCOME=ok
else
    OUTCOME=fail
fi

ROUTINE_SUMMARY="14-daily-lessons-synthesis $DATE: $OUTCOME (n=$N)"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg date "$DATE" \
    --arg outcome "$OUTCOME" \
    --argjson n "$N" \
    '{date: $date, outcome: $outcome, lessons_24h: $n}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome

if [ "$OUTCOME" = fail ]; then
    exit 1
fi
echo "[$ROUTINE] complete"

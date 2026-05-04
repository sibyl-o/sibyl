#!/usr/bin/env bash
# 16-daily-memory-sync — bridge Sibyl's lessons store into Claude Code's auto-memory.
#
# Reads recent synthesis lessons + recurring-detector escalations + manual
# operator notes, asks `claude --print` for memory edits, applies them to
# ~/.claude/projects/-home-sibyl-sibyl/memory/ and writes one
# kind=manual source=auto:daily-memory-sync lesson logging the outcome.
#
# Why: closes the loop between Sibyl's institutional learning (which
# already aggregates via 13-weekly-lessons-synthesis) and the operator's
# Claude Code assistant memory, so future conversations start informed
# by what Sibyl learned overnight.
#
# Cost: ≤1 claude --print call/day (skipped during the script's 12h
# cooldown if a prior sync already ran).
#
# Cron: daily 06:30 ET (10:30 UTC EDT, before 01-morning-health at 11:00).

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=16-daily-memory-sync

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

log "starting daily memory sync"

# Run the sync; capture the structured JSON last-line via tail -1.
SYNC_OUT=$(/home/sibyl/sibyl/.venv/bin/python scripts/daily_memory_sync.py 2>&1 | tee -a "$LOG" | tail -1)

# Parse outcome (tolerate non-JSON last line on error).
N_ADDED=$(echo "$SYNC_OUT"   | jq -r '.added   // [] | length' 2>/dev/null || echo 0)
N_UPDATED=$(echo "$SYNC_OUT" | jq -r '.updated // [] | length' 2>/dev/null || echo 0)
N_REMOVED=$(echo "$SYNC_OUT" | jq -r '.removed // [] | length' 2>/dev/null || echo 0)
SKIPPED=$(echo "$SYNC_OUT"   | jq -r '.skipped // false'       2>/dev/null || echo false)

if [ "$SKIPPED" = "true" ]; then
    log "sync skipped (cooldown or no inputs); silent"
    ROUTINE_SUMMARY=""
else
    log "sync complete: +$N_ADDED ~$N_UPDATED -$N_REMOVED"
    ROUTINE_SUMMARY="16-memory-sync: +$N_ADDED ~$N_UPDATED -$N_REMOVED memory edits"
    ROUTINE_DETAIL_JSON=$(jq -nc \
        --argjson n_added   "${N_ADDED:-0}" \
        --argjson n_updated "${N_UPDATED:-0}" \
        --argjson n_removed "${N_REMOVED:-0}" \
        --arg log "$LOG" \
        '{n_added:$n_added,n_updated:$n_updated,n_removed:$n_removed,log_path:$log}')
    LESSON_DOMAIN="meta"
fi

emit_lesson_routine_outcome
log "done"

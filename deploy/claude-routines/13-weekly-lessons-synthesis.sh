#!/usr/bin/env bash
# Weekly lessons synthesizer (Sun 12:00 UTC).
#
# Reads the last 7d of `lessons` rows + tournament leaderboard, asks
# claude --print for a synthesis (top patterns + new HYPOTHESIS tickets),
# writes one kind=synthesis lesson row + enqueues up to 5 HYPOTHESIS
# tickets in research_queue.
#
# Closes the loop:
#   settlement → anomaly lesson → routine outcomes → SYNTHESIS LESSON
#                                                           ↓
#   tournament round ← HYPOTHESIS ticket ← (auto-enqueued by synthesis)
#
# Cost: 4 claude --print calls/week (panel legs; 5 on quorum fallback).
# Capped at 5 hypotheses to bound downstream tournament-runtime cost.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=13-weekly-lessons-synthesis

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

log "starting weekly synthesis"

# Load env (DB creds, Anthropic key) before invocation.
set -a
# shellcheck disable=SC1091
source /etc/sibyl/env 2>/dev/null
set +a

# Run the synthesizer; capture the structured JSON last-line via tail -1.
SYNTH_OUT=$(uv run python scripts/weekly_lessons_synthesis.py --panel 4 2>&1 | tee -a "$LOG" | tail -1)

# Parse the structured outcome (tolerate non-JSON last line on error)
N_PATTERNS=$(echo "$SYNTH_OUT" | jq -r '.n_patterns // 0' 2>/dev/null || echo 0)
N_TICKETS=$(echo "$SYNTH_OUT" | jq -r '.hypothesis_ticket_ids // [] | length' 2>/dev/null || echo 0)
SYNTH_ID=$(echo "$SYNTH_OUT" | jq -r '.synthesis_lesson_id // "null"' 2>/dev/null || echo "null")

log "synthesis complete: lesson_id=$SYNTH_ID patterns=$N_PATTERNS tickets=$N_TICKETS"

# Emit a routine_outcome lesson on top of the synthesis lesson — records
# the run itself even if the synthesis lesson failed.
ROUTINE_SUMMARY="13-weekly-synthesis: $N_PATTERNS patterns, $N_TICKETS hypotheses spawned"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg synth_id "$SYNTH_ID" \
    --argjson n_patterns "${N_PATTERNS:-0}" \
    --argjson n_tickets "${N_TICKETS:-0}" \
    '{synthesis_lesson_id: $synth_id, n_patterns: $n_patterns, n_hypothesis_tickets: $n_tickets}')
LESSON_DOMAIN="meta"
LESSON_LINKS_JSON=$(jq -nc --arg log "$LOG" '{log_path: $log}')
emit_lesson_routine_outcome

log "done"

#!/usr/bin/env bash
# 17-auto-deprecate-lessons — kill lessons whose conditioned cohort is losing money.
#
# Runs the Phase 3.5 routine that pulls per-lesson PnL from the trades
# table, identifies lessons with mean cohort PnL below the threshold,
# and supersedes them with kind=auto_deprecation rows so relevant_to()
# stops surfacing them.
#
# Cost: zero LLM, ~1s of DB queries. Idempotent — re-runs skip lessons
# already superseded.
#
# Cadence: Sunday 13:00 UTC (between weekly synth at 12:00 UTC and the
# Monday morning routines), so the next synthesizer run sees a freshly
# pruned lesson set.

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=17-auto-deprecate-lessons

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl
log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

log "starting auto-deprecate run"

DEPR_OUT=$(/home/sibyl/sibyl/.venv/bin/python -c "
import json
from sibyl.learning.auto_deprecate import auto_deprecate_underperformers

report = auto_deprecate_underperformers()
print(json.dumps(report.to_dict()))
" 2>&1 | tee -a "$LOG" | tail -1)

N_DEPR=$(echo "$DEPR_OUT" | jq -r '.n_deprecated // 0' 2>/dev/null || echo 0)
N_EVAL=$(echo "$DEPR_OUT" | jq -r '.n_evaluated // 0' 2>/dev/null || echo 0)
N_SKIP=$(echo "$DEPR_OUT" | jq -r '.n_skipped_already_superseded // 0' 2>/dev/null || echo 0)

if [ "$N_DEPR" = "0" ] && [ "$N_EVAL" = "0" ]; then
    log "no candidates evaluated (trades table empty?); silent skip"
    ROUTINE_SUMMARY=""
else
    log "evaluated=$N_EVAL, deprecated=$N_DEPR, skipped_already=$N_SKIP"
    ROUTINE_SUMMARY="17-auto-deprecate: $N_DEPR lessons deprecated ($N_EVAL evaluated, $N_SKIP already-superseded)"
    ROUTINE_DETAIL_JSON=$(jq -nc \
        --argjson n_eval "${N_EVAL:-0}" \
        --argjson n_depr "${N_DEPR:-0}" \
        --argjson n_skip "${N_SKIP:-0}" \
        --arg log "$LOG" \
        '{n_evaluated:$n_eval, n_deprecated:$n_depr, n_skipped:$n_skip, log_path:$log}')
    LESSON_DOMAIN="meta"
fi

emit_lesson_routine_outcome
log "done"

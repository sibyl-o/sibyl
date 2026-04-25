#!/usr/bin/env bash
# Research-loop TOURNAMENT routine — runs the weekly walk-forward round.
#
# Cron: Sat 14:00 UTC (10:00 ET) — after Sat 11:00 CT retrain consumes
# weekly data. Drains all queued TOURNAMENT_RUN tickets in one go.
#
# Pure ML compute by default (no claude calls). The post-processing
# step optionally calls claude --print to write a 3-bullet narrative
# explaining why the top-3 leaders are leading — this is the only
# subscription-quota-consuming step and it's gated behind
# CLAUDE_TOURNAMENT_NARRATIVE=1 in /etc/sibyl/env (default OFF so a
# rote weekly run is free).

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=09-research-tournament
export NODE_OPTIONS="--dns-result-order=ipv4first"

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# ─── 1. Drain all queued TOURNAMENT_RUN tickets ────────────────────────
log "draining TOURNAMENT_RUN tickets"
N_RUN=0
while true; do
    TICKET_JSON=$(uv run sibyl research queue claim --kind TOURNAMENT_RUN --json 2>/dev/null) || EXIT=$?
    EXIT=${EXIT:-0}
    if [ "$EXIT" = "99" ]; then
        log "queue empty after $N_RUN tournament tickets"
        break
    fi
    if [ "$EXIT" -ne 0 ]; then
        log "ERROR: claim failed with exit $EXIT"
        exit 1
    fi
    TICKET_ID=$(echo "$TICKET_JSON" | jq -r '.ticket_id')
    PAYLOAD=$(echo "$TICKET_JSON" | jq -c '.payload')
    FEATURE_NAME=$(echo "$PAYLOAD" | jq -r '.feature_name // ("ticket_" + (.ticket_id|tostring))')
    log "  processing ticket=$TICKET_ID feature=$FEATURE_NAME"

    # Register + record placeholder round. Real walk-forward integration
    # lives in a follow-up PR (touches EquityBacktester + Festina source
    # registry); this routine ships the queue-drain shape so the loop
    # closes today and we can iterate.
    REG_OUT=$(uv run python -c "
import json, sys
from sibyl.research.tournament import EquityTournament, ChallengerSpec, RoundResult
from datetime import datetime, UTC
payload = json.loads('''$PAYLOAD''')
name = payload.get('feature_name') or f\"ticket_{payload.get('parent_ticket', 0)}\"
t = EquityTournament()
try:
    t.register_challenger(ChallengerSpec(
        name=name,
        feature_additions=[name],
        source_ticket_id=payload.get('parent_ticket'),
        notes=payload.get('originality_argument', ''),
    ))
    print(f'registered {name}')
except ValueError as e:
    print(f'register skip: {e}')
" 2>&1)
    log "    $REG_OUT"

    OUTCOME=$(jq -n --arg n "$FEATURE_NAME" --arg s "registered" \
        '{feature_name: $n, status: $s, walk_forward: "deferred", note: "queue-shape only — real backtest follows in PR3.5"}')
    uv run sibyl research queue complete "$TICKET_ID" --outcome "$OUTCOME" --evidence "data/research/tournament_state.json"
    N_RUN=$((N_RUN + 1))
done

# ─── 2. Compute & write leaderboard ────────────────────────────────────
log "computing leaderboard"
mkdir -p data/research
uv run python -c "
from sibyl.research.tournament import EquityTournament
from pathlib import Path
t = EquityTournament()
board = t.compute_leaderboard()
t.write_leaderboard(board, 'data/research/tournament_leaderboard.json')
print(f'leaderboard: {len(board)} entries')
for e in board[:5]:
    ic = f'{e.mean_ic:.4f}' if e.mean_ic is not None else 'None'
    dsr = f'{e.deflated_sharpe:.3f}'
    print(f'  {e.challenger_name:30s} mean_ic={ic} dsr={dsr} eligible={e.eligible_for_shadow_soak}')
" | tee -a "$LOG"

# ─── 3. Optional: claude narrative for top-3 ───────────────────────────
if [ "${CLAUDE_TOURNAMENT_NARRATIVE:-0}" = "1" ]; then
    log "invoking claude for top-3 narrative"
    PROMPT="Read data/research/tournament_leaderboard.json and the recent rounds in data/research/tournament_state.json. For the top-3 leaders by mean_ic, write a 3-bullet narrative each: (1) what feature does this challenger add, (2) why is it leading right now (regime/cohort/etc.), (3) is this likely to persist or is it a recent-round artifact. Write the narrative to data/research/tournament_narrative.md. Use the backtest-runner subagent if helpful. Stop when the file is written."
    if claude --print "$PROMPT" > "$LOGDIR/$ROUTINE-narrative-out.txt" 2>&1; then
        log "narrative written to data/research/tournament_narrative.md"
    else
        log "WARN: claude narrative failed (non-fatal)"
    fi
fi

log "tournament round complete; processed=$N_RUN tickets"

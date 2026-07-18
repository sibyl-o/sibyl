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

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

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

    # Register the challenger if new, then run a real walk-forward IC
    # round via ValueScorer + 252d forward returns from EquityDataStore.
    # Until the mutation engine lands, all challengers reuse the
    # parent_model_id's model_dir — they get the same IC initially,
    # which is the correct baseline for comparing future variants.
    BACKTEST_OUT=$(uv run python <<PYEOF 2>&1
import json
import sys
from datetime import UTC, datetime, timedelta
from sibyl.research.tournament import (
    ChallengerSpec,
    EquityTournament,
    score_round_for_challenger,
)

payload = json.loads('''$PAYLOAD''')
name = payload.get('feature_name') or f"ticket_{payload.get('parent_ticket', 0)}"
parent = payload.get('parent_model_id', 'equities_v7')
model_dir = f"models/{parent}"

t = EquityTournament()
try:
    t.register_challenger(ChallengerSpec(
        name=name,
        parent_model_id=parent,
        feature_additions=payload.get('feature_additions', []),
        hyperparams=payload.get('hyperparams', {}),
        source_ticket_id=payload.get('parent_ticket'),
        notes=payload.get('originality_argument', ''),
    ))
    print(f"registered {name}")
except ValueError as e:
    # Already registered is fine — we're re-running the round.
    print(f"existing challenger: {e}")

# Compute the walk-forward IC.
# as_of = 13 months ago so we have 12 months of forward returns.
as_of = (datetime.now(UTC) - timedelta(days=395)).strftime("%Y-%m-%d")
try:
    result = score_round_for_challenger(
        challenger_name=name,
        model_dir=model_dir,
        as_of=as_of,
        horizon_days=252,
    )
    t.record_round(result)
    out = {
        "feature_name": name,
        "status": "scored",
        "model_dir": model_dir,
        "as_of": as_of,
        "ic": result.ic,
        "n_observations": result.n_observations,
        "n_tickers": result.n_tickers,
        "notes": result.notes,
    }
    print(f"OUTCOME_JSON={json.dumps(out)}")
except Exception as e:
    print(f"BACKTEST_FAILED: {type(e).__name__}: {e}", file=sys.stderr)
    out = {
        "feature_name": name,
        "status": "failed",
        "error": f"{type(e).__name__}: {e}",
    }
    print(f"OUTCOME_JSON={json.dumps(out)}")
PYEOF
)
    log "$BACKTEST_OUT"

    # Extract structured outcome from python output.
    OUTCOME=$(echo "$BACKTEST_OUT" | grep "^OUTCOME_JSON=" | sed 's/^OUTCOME_JSON=//' | tail -1)
    if [ -z "$OUTCOME" ]; then
        OUTCOME=$(jq -n --arg n "$FEATURE_NAME" '{feature_name: $n, status: "no_outcome_emitted"}')
    fi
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
# save_leaderboard() writes the per-domain default path; for equities that is the
# legacy bare tournament_leaderboard.json the digest readers expect (unchanged),
# but the domain-safe primitive means copying this for another domain won't clobber it.
t.save_leaderboard(board)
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
    # --no-fallback: the narrative invocation expects claude to USE TOOLS
    # (read JSON, write markdown). Ollama can't do tool use, so falling
    # back would produce a noisy log without writing the narrative file.
    if uv run python scripts/claude_invoke.py --no-fallback <<< "$PROMPT" > "$LOGDIR/$ROUTINE-narrative-out.txt" 2>>"$LOG"; then
        log "narrative written to data/research/tournament_narrative.md"
    else
        log "WARN: claude narrative failed (non-fatal; circuit-breaker may be open)"
    fi
fi

log "tournament round complete; processed=$N_RUN tickets"

# ─── 4. Auto-promote leaders that pass strict gates ───────────────────
# Strict gates: DSR >= 0.6, streak >= 4, mean_ic > baseline + 0.02.
# Eligible challengers -> shadow_production with audit trail entry +
# Telegram message. Operator has a 24h rollback window via
# `sibyl chatops request DEPRECATE` before the model is trusted.
log "checking strict-gate auto-promotion eligibility"
if uv run sibyl research auto-promote 2>&1 | tee -a "$LOG"; then
    log "auto-promote step completed"
else
    log "WARN: auto-promote step failed (non-fatal -- leaderboard still written)"
fi

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="09-tournament processed $N_RUN tickets, leaderboard written"
ROUTINE_DETAIL_JSON=$(jq -nc --argjson n "$N_RUN" --arg leaderboard "data/research/tournament_leaderboard.json" '{tickets_processed: $n, leaderboard_path: $leaderboard}')
LESSON_DOMAIN="equities"
LESSON_LINKS_JSON=$(jq -nc --arg log "$LOG" '{log_path: $log, leaderboard: "data/research/tournament_leaderboard.json"}')
emit_lesson_routine_outcome

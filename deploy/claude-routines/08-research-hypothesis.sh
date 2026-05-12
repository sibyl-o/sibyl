#!/usr/bin/env bash
# Research-loop HYPOTHESIS routine — drains one HYPOTHESIS ticket per invocation.
#
# Cron: Tue/Thu 03:00 UTC (23:00 ET). Cooperates with 07-research-audit
# (weeknights 02:00 UTC) for concurrency=2.
#
# Each ticket payload includes a paper URL or arxiv ID + the existing
# v7 feature pool path. The feature-engineer subagent reads the paper
# and proposes 1-3 feature variants regularized for originality
# (cosine distance to the existing pool). Output gets queued as
# TOURNAMENT_RUN tickets — the tournament runner then evaluates them.

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=08-research-hypothesis
export NODE_OPTIONS="--dns-result-order=ipv4first"

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# ─── 1. Claim a ticket ────────────────────────────────────────────────
log "claiming next HYPOTHESIS ticket"
TICKET_JSON=$(uv run sibyl research queue claim --kind HYPOTHESIS --json 2>/dev/null) || EXIT=$?
EXIT=${EXIT:-0}
if [ "$EXIT" = "99" ]; then
    log "no HYPOTHESIS tickets queued — exiting clean"
    exit 0
fi
if [ "$EXIT" -ne 0 ]; then
    log "ERROR: claim failed with exit $EXIT"
    exit 1
fi

TICKET_ID=$(echo "$TICKET_JSON" | jq -r '.ticket_id')
PAYLOAD=$(echo "$TICKET_JSON" | jq -c '.payload')
PAPER_URL=$(echo "$PAYLOAD" | jq -r '.paper_url // .url // ""')
PAPER_TITLE=$(echo "$PAYLOAD" | jq -r '.title // ""')
ARXIV_ID=$(echo "$PAYLOAD" | jq -r '.arxiv_id // ""')

log "claimed ticket=$TICKET_ID arxiv=$ARXIV_ID paper=$PAPER_URL"

FEATURE_POOL=models/equities_v7/feature_names.json
if [ ! -f "$FEATURE_POOL" ]; then
    log "WARN: $FEATURE_POOL missing; feature-engineer cannot regularize against existing pool"
fi

# ─── 2. Build the prompt that delegates to feature-engineer ───────────
read -r -d '' PROMPT <<EOF || true
Use the feature-engineer subagent (or read .claude/agents/feature-engineer.md and act on its
patterns) to:

1. Read the paper at: ${PAPER_URL:-(no URL — use arxiv_id $ARXIV_ID via WebFetch)}
   Title: ${PAPER_TITLE:-(unknown)}
2. Identify 1-3 candidate features for the Equities domain (long-horizon value investing,
   252-day prediction horizon, LightGBM LambdaRank ranker).
3. For each candidate, REGULARIZE for originality vs the existing 497-feature pool at
   $FEATURE_POOL. Reject candidates whose semantic content is already covered.
4. For each surviving candidate, write a feature spec that points to the precise extractor
   change needed (file path, function name, formula, point-in-time considerations).
5. DO NOT write code yet. The tournament runner consumes these specs and decides whether
   to backtest them.

Output format: a single JSON object on stdout, no other text. Schema:
{
  "paper_url": "${PAPER_URL}",
  "paper_summary": "<≤300 chars>",
  "candidates": [
    {
      "feature_name": "snake_case_name",
      "category": "value|quality|momentum|sentiment|microstructure|macro|other",
      "formula_or_method": "<≤500 chars; can reference existing extractors>",
      "data_dependencies": ["fundamentals_quarterly", "..."],
      "horizon_compatible": true,
      "originality_argument": "<why this isn't covered by current pool>",
      "extractor_target_file": "src/sibyl/domains/equities/features/<name>.py",
      "estimated_effort_hours": <int>,
      "recommend_backtest": <true if this is worth ML compute>
    }
  ],
  "rejected_candidates": [
    {"name": "...", "reason": "<why we discarded — usually 'duplicates X'>"}
  ]
}
EOF

log "invoking claude (with Ollama fallback) — paper read + originality check + spec"
CLAUDE_OUT="$LOGDIR/$ROUTINE-$TICKET_ID-out.txt"
if ! uv run python scripts/claude_invoke.py <<< "$PROMPT" > "$CLAUDE_OUT" 2>>"$LOG"; then
    log "ERROR: claude_invoke exited non-zero (both providers failed?)"
    uv run sibyl research queue fail "$TICKET_ID" --error "claude_invoke exited non-zero; see $CLAUDE_OUT" --retry || true
    exit 2
fi
log "claude returned $(wc -c < "$CLAUDE_OUT") bytes"

OUTCOME_JSON=$(awk '/^\{/,/^\}/' "$CLAUDE_OUT" | head -c 200000)
if ! echo "$OUTCOME_JSON" | jq -e . >/dev/null 2>&1; then
    log "ERROR: claude output not valid JSON"
    uv run sibyl research queue fail "$TICKET_ID" --error "output not valid JSON" --retry || true
    exit 3
fi

# ─── 3. Queue accepted candidates as TOURNAMENT_RUN tickets ───────────
ACCEPTED=$(echo "$OUTCOME_JSON" | jq -c '[.candidates[]? | select(.recommend_backtest == true)]')
N_ACCEPTED=$(echo "$ACCEPTED" | jq 'length')
log "accepted $N_ACCEPTED candidates for tournament backtest"

CHILD_TICKETS="[]"
if [ "${N_ACCEPTED:-0}" -gt 0 ]; then
    while IFS= read -r CAND; do
        FEATURE_NAME=$(echo "$CAND" | jq -r '.feature_name')
        TOURNEY_PAYLOAD=$(echo "$CAND" | jq --arg pid "$TICKET_ID" \
            '. + {parent_ticket: ($pid | tonumber), source: "hypothesis"}')
        if CHILD=$(uv run sibyl research queue enqueue TOURNAMENT_RUN "$TOURNEY_PAYLOAD" --priority 6 2>&1); then
            log "  + queued tournament for $FEATURE_NAME"
            CHILD_TICKETS=$(echo "$CHILD_TICKETS" | jq --arg n "$FEATURE_NAME" '. + [$n]')
        else
            log "  ! failed to queue tournament for $FEATURE_NAME: $CHILD"
        fi
    done < <(echo "$ACCEPTED" | jq -c '.[]')
fi

# ─── 4. Mark ticket completed ─────────────────────────────────────────
ENRICHED=$(echo "$OUTCOME_JSON" | jq --argjson c "$CHILD_TICKETS" '. + {child_tournament_features: $c}')
uv run sibyl research queue complete "$TICKET_ID" --outcome "$ENRICHED" --evidence "$CLAUDE_OUT"
log "completed ticket=$TICKET_ID; spawned $N_ACCEPTED tournament tickets"

# ─── Emit lesson row ──────────────────────────────────────────────────
ROUTINE_SUMMARY="08-hypothesis ticket=$TICKET_ID spawned $N_ACCEPTED tournament features"
ROUTINE_DETAIL_JSON=$(echo "$OUTCOME_JSON" | jq -c --argjson tid "$TICKET_ID" --argjson n "$N_ACCEPTED" --argjson c "$CHILD_TICKETS" '. + {ticket_id: $tid, n_accepted: $n, child_tournament_features: $c}')
LESSON_DOMAIN="equities"
LESSON_LINKS_JSON=$(jq -nc --argjson tid "$TICKET_ID" --argjson c "$CHILD_TICKETS" --arg log "$LOG" --arg out "$CLAUDE_OUT" '{ticket_id: $tid, child_ticket_ids: $c, log_path: $log, claude_output: $out}')
emit_lesson_routine_outcome

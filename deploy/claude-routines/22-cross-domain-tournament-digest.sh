#!/usr/bin/env bash
# Cross-domain tournament digest (Sun 14:00 UTC).
#
# Reads each domain's tournament leaderboard + the last 7d of
# cross-domain lessons, asks claude --print to identify patterns that
# span domains (e.g. "MLB drift coincides with weather regime change",
# "FOMC week distorts equity factor IR by N bp"), and emits up to 3
# cross-domain HYPOTHESIS tickets back into research_queue.
#
# Closes a loop the per-domain weekly synthesizer (routine 13) can't
# close on its own: synthesis 13 reads lessons within a single domain
# silo; this routine bridges across them. ADR-005 §6.
#
# Schedule: Sun 14:00 UTC — runs after the weekly synthesizer (12:00)
# and the auto-deprecate sweep (13:00) so it sees a fresh, pruned
# state. Cost: 1 claude --print call/week. Hypothesis cap = 3 to bound
# downstream tournament-runtime cost (synthesis already caps at 5;
# combined cap of 8/week fits under the gmk Max-plan routine budget).

set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=22-cross-domain-tournament-digest

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

log "starting cross-domain tournament digest"

# Load env (DB creds, Anthropic key) before invocation.
set -a
# shellcheck disable=SC1091
source /etc/sibyl/env 2>/dev/null
set +a

# Run the digest; capture the structured JSON last-line via tail -1.
DIGEST_OUT=$(uv run python scripts/cross_domain_tournament_digest.py 2>&1 | tee -a "$LOG" | tail -1)

# Parse the structured outcome (tolerate non-JSON last line on error).
N_DOMAINS=$(echo "$DIGEST_OUT" | jq -r '.n_domains_seen // 0' 2>/dev/null || echo 0)
N_PATTERNS=$(echo "$DIGEST_OUT" | jq -r '.n_patterns // 0' 2>/dev/null || echo 0)
N_TICKETS=$(echo "$DIGEST_OUT" | jq -r '.hypothesis_ticket_ids // [] | length' 2>/dev/null || echo 0)
DIGEST_ID=$(echo "$DIGEST_OUT" | jq -r '.digest_lesson_id // "null"' 2>/dev/null || echo "null")
PROVIDER=$(echo "$DIGEST_OUT" | jq -r '.provider // "unknown"' 2>/dev/null || echo "unknown")

log "digest complete: lesson_id=$DIGEST_ID provider=$PROVIDER domains=$N_DOMAINS patterns=$N_PATTERNS tickets=$N_TICKETS"

# Emit a routine_outcome lesson recording the run regardless of whether
# the digest lesson itself was written. Lets the dashboard surface
# routine cadence + provider mix.
ROUTINE_SUMMARY="22-cross-domain-digest: $N_DOMAINS domains seen, $N_PATTERNS patterns, $N_TICKETS hypotheses spawned ($PROVIDER)"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg digest_id "$DIGEST_ID" \
    --arg provider "$PROVIDER" \
    --argjson n_domains "${N_DOMAINS:-0}" \
    --argjson n_patterns "${N_PATTERNS:-0}" \
    --argjson n_tickets "${N_TICKETS:-0}" \
    '{digest_lesson_id: $digest_id, provider: $provider, n_domains_seen: $n_domains, n_patterns: $n_patterns, n_hypothesis_tickets: $n_tickets}')
LESSON_DOMAIN="meta"
LESSON_LINKS_JSON=$(jq -nc --arg log "$LOG" '{log_path: $log}')
emit_lesson_routine_outcome

log "done"

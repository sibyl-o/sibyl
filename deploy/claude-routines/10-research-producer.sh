#!/usr/bin/env bash
# Research-loop ticket producer — drops AUDIT, HYPOTHESIS, TOURNAMENT_RUN
# tickets into research_queue on a weekly cadence.
#
# Pure shell + Python one-liners; no claude calls (zero LLM cost).
#
# Modes (selected by first argument):
#   produce-audit       Sun 22:00 ET — drop 1 AUDIT ticket per Sibyl module/domain
#   produce-hypothesis  Mon 06:00 ET — fetch latest arxiv-fin papers, drop 1
#                       HYPOTHESIS ticket per paper (max 5/week)
#   produce-tournament  Sat 08:00 ET — drop 1 TOURNAMENT_RUN ticket per
#                       currently-active challenger (cap = MAX_ACTIVE_CHALLENGERS)

set -euo pipefail

export PATH="$HOME/.local/bin:/home/sibyl/.nvm/versions/node/v24.15.0/bin:$PATH"
export ROUTINE=10-research-producer

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
LOG="$LOGDIR/$ROUTINE-$(date -u +%FT%H%M%S).log"

cd /home/sibyl/sibyl

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$LOG"; }

DATE=$(date -u +%F)

MODE="${1:-}"
if [ -z "$MODE" ]; then
    echo "usage: $0 {produce-audit|produce-hypothesis|produce-tournament}" >&2
    exit 2
fi

case "$MODE" in
    produce-audit)
        log "producing AUDIT tickets — one per Sibyl module/domain"
        # Top-level modules where bugs hurt: domains + risk + execution + learning.
        # Skip shared/, base.py, registry.py — those don't have models to audit.
        TARGETS=(
            "src/sibyl/domains/nfl/"
            "src/sibyl/domains/crypto/"
            "src/sibyl/domains/economics/"
            "src/sibyl/domains/mlb/"
            "src/sibyl/domains/nhl/"
            "src/sibyl/domains/weather/"
            "src/sibyl/domains/equities/"
            "src/sibyl/risk/"
            "src/sibyl/execution/"
            "src/sibyl/learning/"
        )
        N=0
        for path in "${TARGETS[@]}"; do
            PAYLOAD=$(jq -n --arg p "$path" '{path: $p, scope: "weekly_audit"}')
            if TID=$(uv run sibyl research queue enqueue AUDIT "$PAYLOAD" --priority 5 2>&1); then
                log "  + queued audit for $path"
                N=$((N + 1))
            else
                log "  ! failed for $path: $TID"
            fi
        done
        log "produced $N AUDIT tickets"
        ;;

    produce-hypothesis)
        log "producing HYPOTHESIS tickets from recent arxiv-fin papers"
        # Filter on source.type=="arxiv" (NOT access_method) — that's the
        # field scan_source uses to dispatch to scan_arxiv. Each arxiv
        # source returns a query URL; we then fetch + parse the XML
        # response inline to get actual paper titles + abs URLs.
        # Cap at 5 papers/week to keep DSR penalty manageable.
        PAPERS=$(uv run python <<PYEOF 2>"$LOG.scout-stderr"
import json
import httpx
from sibyl.research.scout import ResearchScout

scout = ResearchScout()
arxiv_sources = [s for s in scout.sources if s.type == "arxiv"]
papers = []
seen_ids = set()
for src in arxiv_sources:
    r = scout.scan_arxiv(src)
    if not r.urls:
        continue
    query_url = r.urls[0]
    try:
        resp = httpx.get(query_url, timeout=30.0)
        if resp.status_code != 200:
            continue
        parsed = scout.parse_arxiv_xml(resp.text)
    except Exception:
        continue
    for entry in parsed:
        arxiv_id = entry.get("arxiv_id", "")
        if not arxiv_id or arxiv_id in seen_ids:
            continue
        seen_ids.add(arxiv_id)
        papers.append({
            "url": entry.get("url", ""),
            "title": entry.get("title", "").strip().replace("\n", " "),
            "source": r.source,
            "arxiv_id": arxiv_id,
            "summary": entry.get("summary", "").strip().replace("\n", " ")[:500],
        })
        if len(papers) >= 5:
            break
    if len(papers) >= 5:
        break
print(json.dumps(papers))
PYEOF
) || true

        if [ -z "$PAPERS" ] || [ "$PAPERS" = "[]" ]; then
            log "no fresh arxiv papers (sources may have just been scanned)"
            log "stderr from scout: $(cat $LOG.scout-stderr 2>/dev/null | head -5)"
            exit 0
        fi

        N=0
        while IFS= read -r PAPER; do
            URL=$(echo "$PAPER" | jq -r '.url')
            TITLE=$(echo "$PAPER" | jq -r '.title')
            ARXIV_ID=$(echo "$URL" | grep -oE 'arxiv\.org/(abs|pdf)/[0-9]{4}\.[0-9]{4,5}' | sed -E 's|.*/(.*)|\1|' | head -1)
            # origin=paper_intake (2026-08-05): without it the daily 04:30
            # hypothesis_to_tournament materializer terminal-failed these as
            # unsupported_origin, destroying whatever the Tue/Thu 03:00 reader
            # hadn't consumed yet.
            PAYLOAD=$(jq -n --arg u "$URL" --arg t "$TITLE" --arg a "${ARXIV_ID:-}" \
                '{paper_url: $u, title: $t, arxiv_id: $a, origin: "paper_intake"}')
            if TID=$(uv run sibyl research queue enqueue HYPOTHESIS "$PAYLOAD" --priority 4 2>&1); then
                log "  + queued hypothesis: $TITLE"
                N=$((N + 1))
            else
                log "  ! failed for $TITLE: $TID"
            fi
        done < <(echo "$PAPERS" | jq -c '.[]')
        log "produced $N HYPOTHESIS tickets"
        ;;

    produce-tournament)
        log "producing TOURNAMENT_RUN tickets for active challengers"
        # One ticket per active challenger. The 09-tournament routine drains
        # them on Saturday morning. Skip if there are no challengers (e.g.,
        # before any HYPOTHESIS tickets have spawned variants).
        N=$(uv run python -c "
import json
from sibyl.research.tournament import EquityTournament
from sibyl.research.queue import ResearchQueue
t = EquityTournament()
q = ResearchQueue()
n = 0
for spec in t.list_challengers(active_only=True):
    payload = {
        'feature_name': spec.name,
        'parent_model_id': spec.parent_model_id,
        'feature_additions': spec.feature_additions,
        'hyperparams': spec.hyperparams,
        'parent_ticket': spec.source_ticket_id,
        'source': 'weekly_round',
    }
    q.enqueue('TOURNAMENT_RUN', payload, priority=6)
    n += 1
print(n)
" 2>&1) || N=0
        log "produced $N TOURNAMENT_RUN tickets"
        ;;

    *)
        echo "unknown mode: $MODE" >&2
        echo "valid: produce-audit | produce-hypothesis | produce-tournament" >&2
        exit 2
        ;;
esac

log "done"

ROUTINE_SUMMARY="10-research-producer($MODE) $DATE: tickets=${N:-0}"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg date "$DATE" \
    --arg mode "$MODE" \
    --argjson tickets "${N:-0}" \
    '{date: $date, mode: $mode, tickets_produced: $tickets}')
LESSON_DOMAIN="research"
LESSON_LINKS_JSON=$(jq -nc --arg log "$LOG" '{log_path: $log}')
emit_lesson_routine_outcome

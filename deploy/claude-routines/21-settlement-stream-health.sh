#!/usr/bin/env bash
# 21-settlement-stream-health — detect stalled per-domain settlement streams.
#
# Reads sibyl_events (channel='settlement') grouped by domain over the last
# 24h and 7d. A domain is flagged STALLED if:
#   - it had ≥ 5 settlement events in days 2-7 (so it's a known-active
#     producer), AND
#   - it has 0 settlement events in the last 24h
#
# A "fresh" domain (no events in 7d) is NOT flagged — it's not stalled,
# it just hasn't started. Fresh-vs-stalled is the load-bearing distinction
# for actionable alerts.
#
# Always emits one umbrella routine_outcome lesson with the per-domain
# event-count table. Emits one extra lesson per STALLED domain. Sends a
# single aggregated Telegram alert if ≥ 1 domain stalled.
#
# Cost: zero LLM, ~2s of Python + a single PG round-trip.
# Falls back to a clean "PG unreachable" lesson if the database is down,
# so the routine still produces an audit row even on full DB outage.
#
# Cadence: daily 11:00 UTC.

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=21-settlement-stream-health

SIBYL_HOME="${SIBYL_HOME:-/home/sibyl/sibyl}"
LOGDIR=/home/sibyl/claude-routines/logs
DATE=$(date -u +%F)
DATE_HOUR=$(date -u +%FT%H)
mkdir -p "$LOGDIR"
RUN_LOG="$LOGDIR/$ROUTINE-$DATE_HOUR.log"

cd "$SIBYL_HOME"

# shellcheck disable=SC1091
source "$(dirname "$0")/_lib_lessons.sh"

# Pull telegram_notify (sourced); silently degrades to no-op if missing.
# shellcheck disable=SC1091
source "$SIBYL_HOME/scripts/lib/telegram_notify.sh" 2>/dev/null || true

# Idempotency: skip if this hour already wrote a DONE marker.
if [ -f "$RUN_LOG" ] && grep -q "^DONE " "$RUN_LOG"; then
    echo "[$ROUTINE] already ran this hour; silent skip"
    exit 0
fi
: > "$RUN_LOG"

log() { printf '[%s] %s\n' "$(date -u +%FT%T)" "$*" | tee -a "$RUN_LOG"; }
log "starting settlement-stream health check"

# ─── 1. PG query: per-domain event counts over 24h + 7d ────────────────────
HEALTH_JSON=$(/home/sibyl/sibyl/.venv/bin/python - <<'PY' 2>>"$RUN_LOG"
import json
import sys

STALL_BACKLOG_THRESHOLD = 5  # need ≥ 5 events in days 2-7 to be "known active"

try:
    from sibyl.db import get_db
    db = get_db()
    rows = db.fetch_all(
        """
        SELECT domain,
               COUNT(*) FILTER (
                   WHERE created_at > now() - interval '24 hours'
               )::int AS events_24h,
               COUNT(*) FILTER (
                   WHERE created_at > now() - interval '7 days'
                     AND created_at <= now() - interval '24 hours'
               )::int AS events_2_7d,
               MAX(created_at)::text AS last_event
        FROM sibyl_events
        WHERE channel = 'settlement'
          AND created_at > now() - interval '7 days'
          AND domain IS NOT NULL
        GROUP BY domain
        ORDER BY domain
        """
    )
except Exception as exc:  # noqa: BLE001
    print(json.dumps({"error": f"PG unreachable: {exc}", "domains": []}))
    sys.exit(0)

domains = []
stalled = []
for row in rows or []:
    d = {
        "domain": row["domain"],
        "events_24h": int(row["events_24h"]),
        "events_2_7d": int(row["events_2_7d"]),
        "last_event": row["last_event"],
    }
    domains.append(d)
    # Stalled: known-active producer (≥5 in days 2-7) with 0 in last 24h
    if d["events_2_7d"] >= STALL_BACKLOG_THRESHOLD and d["events_24h"] == 0:
        stalled.append(d)

print(json.dumps({"domains": domains, "stalled": stalled}))
PY
)

if [ -z "$HEALTH_JSON" ]; then
    log "ERROR: empty health JSON; aborting"
    ROUTINE_SUMMARY="$ROUTINE: python helper produced no output"
    ROUTINE_DETAIL_JSON='{"error":"empty_helper_output"}'
    LESSON_DOMAIN="meta"
    emit_lesson_routine_outcome || true
    echo "DONE error" >> "$RUN_LOG"
    exit 0
fi

# ─── 2. Parse + report ─────────────────────────────────────────────────────
ERROR_FROM_PG=$(echo "$HEALTH_JSON" | /home/sibyl/sibyl/.venv/bin/python -c \
    "import json,sys; print(json.load(sys.stdin).get('error',''))" 2>/dev/null || echo "")

if [ -n "$ERROR_FROM_PG" ]; then
    log "PG unreachable: $ERROR_FROM_PG"
    ROUTINE_SUMMARY="$ROUTINE: PG unreachable, no health check possible"
    ROUTINE_DETAIL_JSON=$(printf '{"error":%s}' "$(printf '%s' "$ERROR_FROM_PG" | /home/sibyl/sibyl/.venv/bin/python -c 'import json,sys; print(json.dumps(sys.stdin.read()))')")
    LESSON_DOMAIN="meta"
    emit_lesson_routine_outcome || true
    echo "DONE pg_down" >> "$RUN_LOG"
    exit 0
fi

DOMAIN_COUNT=$(echo "$HEALTH_JSON" | /home/sibyl/sibyl/.venv/bin/python -c \
    "import json,sys; print(len(json.load(sys.stdin)['domains']))")
STALLED_COUNT=$(echo "$HEALTH_JSON" | /home/sibyl/sibyl/.venv/bin/python -c \
    "import json,sys; print(len(json.load(sys.stdin)['stalled']))")

log "scanned $DOMAIN_COUNT active domains; $STALLED_COUNT stalled"

# ─── 3. Always emit umbrella lesson with the per-domain table ──────────────
ROUTINE_SUMMARY="$ROUTINE: $DOMAIN_COUNT domains active in last 7d, $STALLED_COUNT stalled in last 24h"
ROUTINE_DETAIL_JSON="$HEALTH_JSON"
LESSON_DOMAIN="meta"
LESSON_CONFIDENCE="0.95"
emit_lesson_routine_outcome || true

# ─── 4. Per-stalled-domain lessons + Telegram alert ────────────────────────
if [ "$STALLED_COUNT" -gt 0 ]; then
    log "stalled domains detected; emitting per-domain lessons"

    # Iterate stalled domains
    echo "$HEALTH_JSON" | /home/sibyl/sibyl/.venv/bin/python -c "
import json, sys
data = json.load(sys.stdin)
for d in data['stalled']:
    print(f\"{d['domain']}|{d['events_2_7d']}|{d['last_event']}\")
" | while IFS='|' read -r domain events_2_7d last_event; do
        log "  STALLED: $domain (last_event=$last_event, prior 7d=$events_2_7d)"

        ROUTINE_SUMMARY="settlement-stream STALLED: $domain (no events in 24h, prior 7d had $events_2_7d)"
        ROUTINE_DETAIL_JSON=$(printf '{"domain":"%s","events_24h":0,"events_2_7d":%s,"last_event":"%s"}' \
            "$domain" "$events_2_7d" "$last_event")
        LESSON_DOMAIN="$domain"
        LESSON_CONFIDENCE="0.85"
        emit_lesson_routine_outcome || true
    done

    # Aggregated Telegram alert
    if command -v telegram_send >/dev/null 2>&1; then
        STALLED_LIST=$(echo "$HEALTH_JSON" | /home/sibyl/sibyl/.venv/bin/python -c \
            "import json,sys; print(', '.join(d['domain'] for d in json.load(sys.stdin)['stalled']))")
        telegram_send "🛑 settlement-stream-health: $STALLED_COUNT stalled domain(s): $STALLED_LIST" || true
    fi
fi

echo "DONE ok stalled=$STALLED_COUNT" >> "$RUN_LOG"
log "complete"

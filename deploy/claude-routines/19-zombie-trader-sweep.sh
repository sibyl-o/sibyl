#!/usr/bin/env bash
# 19-zombie-trader-sweep — find paper traders that open positions but never settle.
#
# A "zombie" book is one that:
#   - has ≥ 10 open positions, AND
#   - has realized_pnl_cents == 0 (nothing has ever closed), AND
#   - has len(pnl_history) ≥ 100 (this isn't just a fresh boot)
#
# Cross-references with sibyl_events (channel='settlement') filtered by
# domain over the last 7 days — if a zombie domain shows zero settlement
# events, that's the smoking gun (signals fire, fills happen, but the
# settlement bus never closes the loop).
#
# On any zombie detected:
#   - one routine_outcome lesson per zombie (with detail JSON)
#   - one Telegram alert via scripts/lib/telegram_notify.sh
#
# Cost: zero LLM, ~1s of Python + a single PG round-trip per domain.
# Both the file scan and the PG count are wrapped in try/except so the
# routine still emits a clean lesson even on a fully-down database.
#
# Cadence: daily 12:30 UTC.

set -euo pipefail

export PATH="$HOME/.local/bin:$PATH"
export ROUTINE=19-zombie-trader-sweep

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
log "starting zombie sweep"

# ─── 1. File scan: identify zombie books from data/paper_*_state.json ──────
ZOMBIES_JSON=$(/home/sibyl/sibyl/.venv/bin/python - <<'PY' 2>>"$RUN_LOG"
import glob, json, os
ZOMBIE_OPEN_THRESHOLD = 10
ZOMBIE_HISTORY_THRESHOLD = 100
zombies = []
for path in sorted(glob.glob("data/paper_*_state.json")):
    domain = os.path.basename(path).removeprefix("paper_").removesuffix("_state.json")
    try:
        with open(path) as fh:
            d = json.load(fh)
        positions = d.get("positions") or {}
        n_open = len(positions) if isinstance(positions, (dict, list)) else 0
        realized = int(d.get("realized_pnl_cents", 0) or 0)
        history = d.get("pnl_history") or []
        n_history = len(history) if isinstance(history, list) else 0
        if (n_open >= ZOMBIE_OPEN_THRESHOLD
            and realized == 0
            and n_history >= ZOMBIE_HISTORY_THRESHOLD):
            zombies.append({
                "domain": domain,
                "state_path": path,
                "open_positions": n_open,
                "realized_pnl_cents": realized,
                "pnl_history_len": n_history,
            })
    except Exception as e:
        # Don't include parse-failures in zombies; they're a different alert.
        continue
print(json.dumps(zombies, separators=(",", ":")))
PY
) || ZOMBIES_JSON='[]'

if ! echo "$ZOMBIES_JSON" | jq empty >/dev/null 2>&1; then
    log "ZOMBIES_JSON not valid JSON; defaulting to []"
    ZOMBIES_JSON='[]'
fi

N_ZOMBIES=$(echo "$ZOMBIES_JSON" | jq -r 'length')
log "candidate zombie domains: $N_ZOMBIES"

# ─── 2. Cross-reference with sibyl_events.channel='settlement' (7d) ────────
# For each zombie, count settlement events in the last 7 days. Zero events
# is the smoking gun. PG-down → settlement_events_7d="unknown".
ENRICHED_JSON=$( {
    set -a; source /etc/sibyl/env 2>/dev/null; set +a
    /home/sibyl/sibyl/.venv/bin/python - "$ZOMBIES_JSON" <<'PY' 2>>"$RUN_LOG"
import json, sys
zombies = json.loads(sys.argv[1] or "[]")
if not zombies:
    print(json.dumps({"zombies": [], "pg_ok": True}))
    raise SystemExit(0)
pg_ok = False
try:
    from sibyl.db import get_db
    db = get_db()
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            for z in zombies:
                try:
                    cur.execute(
                        """
                        SELECT count(*) FROM sibyl_events
                        WHERE channel = 'settlement'
                          AND domain = %s
                          AND created_at > now() - interval '7 days'
                        """,
                        (z["domain"],),
                    )
                    row = cur.fetchone()
                    z["settlement_events_7d"] = int(row[0] if row else 0)
                except Exception as inner:
                    z["settlement_events_7d"] = None
                    z["settlement_query_error"] = f"{type(inner).__name__}: {inner}"
    pg_ok = True
except Exception as e:
    for z in zombies:
        z["settlement_events_7d"] = None
        z["settlement_query_error"] = f"pg_unavailable: {type(e).__name__}: {e}"
print(json.dumps({"zombies": zombies, "pg_ok": pg_ok}, separators=(",", ":")))
PY
} || echo '{"zombies":[],"pg_ok":false,"error":"shell_subshell_failed"}')

if ! echo "$ENRICHED_JSON" | jq empty >/dev/null 2>&1; then
    log "ENRICHED_JSON not valid JSON; rebuilding minimal payload"
    ENRICHED_JSON=$(jq -nc --argjson z "$ZOMBIES_JSON" '{zombies:$z, pg_ok:false}')
fi

PG_OK=$(echo "$ENRICHED_JSON" | jq -r '.pg_ok // false')
ENRICHED_ZOMBIES=$(echo "$ENRICHED_JSON" | jq -c '.zombies // []')

# ─── 3. Per-zombie lesson + Telegram alert ─────────────────────────────────
# Single Telegram message aggregates all zombies (avoid spamming on a 7-domain breach).
TELEGRAM_BODY=""
echo "$ENRICHED_ZOMBIES" | jq -c '.[]' 2>/dev/null | while IFS= read -r z; do
    [ -z "$z" ] && continue
    domain=$(echo "$z" | jq -r '.domain')
    open_count=$(echo "$z" | jq -r '.open_positions')
    history_len=$(echo "$z" | jq -r '.pnl_history_len')
    settle_7d=$(echo "$z" | jq -r '.settlement_events_7d // "unknown"')
    summary="19-zombie-sweep ZOMBIE detected: domain=$domain open=$open_count history=$history_len settled_7d=$settle_7d"
    log "$summary"
    emit_lesson_generic "routine_outcome" "$summary" "$z" "$domain" ""
done

# Build telegram body separately (subshell vars don't propagate).
if [ "$N_ZOMBIES" -gt 0 ]; then
    TELEGRAM_BODY=$(echo "$ENRICHED_ZOMBIES" | jq -r '
        .[] |
        "- \(.domain): open=\(.open_positions) hist=\(.pnl_history_len) settled_7d=\(.settlement_events_7d // "?")"
    ' 2>/dev/null)
    TELEGRAM_BODY="${TELEGRAM_BODY}
PG ok: $PG_OK"
    if command -v telegram_notify >/dev/null 2>&1; then
        SIBYL_TELEGRAM_FAST=1 telegram_notify \
            "Sibyl ZOMBIE TRADER ALERT (${N_ZOMBIES} domain$([ "$N_ZOMBIES" -gt 1 ] && echo s))" \
            "$TELEGRAM_BODY" || log "telegram_notify failed (non-fatal)"
    else
        log "telegram_notify not available; skipping alert"
    fi
fi

# ─── 4. Always-emit umbrella lesson ────────────────────────────────────────
ROUTINE_SUMMARY="19-zombie-sweep $DATE: zombies=$N_ZOMBIES (pg_ok=$PG_OK)"
ROUTINE_DETAIL_JSON=$(jq -nc \
    --arg date "$DATE" \
    --argjson n "$N_ZOMBIES" \
    --arg pg_ok "$PG_OK" \
    --argjson zombies "$ENRICHED_ZOMBIES" \
    --arg log_path "$RUN_LOG" \
    '{date:$date, n_zombies:$n, pg_ok:$pg_ok, zombies:$zombies, log_path:$log_path}')
LESSON_DOMAIN="meta"
emit_lesson_routine_outcome

echo "DONE $DATE_HOUR zombies=$N_ZOMBIES" >> "$RUN_LOG"
log "complete: zombies=$N_ZOMBIES"

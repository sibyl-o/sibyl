#!/usr/bin/env bash
# MLB retrain trigger — fires when newly-completed games land.
#
# Phase 2 pattern variant: DB-backed sentinel rather than parquet mtime.
# Polls mlb_games for settled games (home_score IS NOT NULL) and fires
# `sibyl train mlb` when at least N new games have settled — avoids
# retraining on every individual game completion (single-game data
# moves the model marginally; daily-cohort retrains capture more).
#
# Sentinel = COUNT of all-time settled games (P0-3, 2026-07-24). The old
# `game_id > last_game_id` watermark assumed monotonic ids — MLB gamePk is
# NOT monotonic across seasons, which left this trigger a silent hourly
# no-op from 2026-05-09 (sentinel 825108 exceeded every 2026 id). A count
# is monotonic by construction; a SHRINK (delete-season-then-reingest)
# re-anchors without firing, and a missing/legacy watermark migrates
# without firing (no first-run mega-batch retrain).
#
# Output dir carries the UTC time (P0-3): the gated weekly path owns the
# date-only models/mlb_<date> name (its MODEL_ID feeds the promotion gate);
# a date-only name HERE could silently overwrite a same-day gate-passed
# promotion while _auto_register_model preserves its `production` status.
# Time-suffixed dirs mirror the crypto convention and always register as a
# fresh experimental candidate — which the Sunday gate then evaluates like
# any other.
#
# Schedule via systemd timer: every 1h during MLB season.
#
# Exit codes:
#   0  no-op (no fresh games / watermark migrate) OR retrain dispatched ok
#   1  retrain failed
#   2  PG transient error (silent for cron)

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"
STATE_DIR=/home/sibyl/claude-routines/state
STATE_FILE="$STATE_DIR/mlb_last_trigger.json"
LOG_DIR=/home/sibyl/claude-routines/logs
LOG="$LOG_DIR/retrain-mlb-trigger.log"
NEW_MODEL_DIR="$REPO/models/mlb_$(date -u +%Y%m%d_%H%M%S)"
MIN_NEW_GAMES=10  # ≥10 settled games since last trigger (≈ a daily slate)

mkdir -p "$STATE_DIR" "$LOG_DIR"

# Single-instance guard (panel 3-leg consensus): an overlapping run —
# slow training past the hourly timer, or a manual invocation — must
# exit immediately, not race the watermark/state file or share an
# output dir.
exec 9> "$STATE_FILE.lock"
if ! flock -n 9; then
    echo "another on-completion run holds $STATE_FILE.lock; exiting" >&2
    exit 0
fi

# shellcheck disable=SC1091
set -a; source /etc/sibyl/env 2>/dev/null; set +a
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source "$REPO/scripts/lib/telegram_notify.sh" 2>/dev/null || true

log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }
notify() { command -v telegram_notify >/dev/null && telegram_notify "$1" "$2" || true; }

write_state() { # $1=settled_total $2=outcome $3=n_in_batch
    jq -n --argjson st "$1" --arg t "$(date -u +%FT%TZ)" --arg o "$2" --argjson n "$3" \
        '{settled_total: $st, triggered_at: $t, last_outcome: $o, n_games_in_batch: $n}' \
        > "$STATE_FILE"
}

# Read the settled-count watermark. Legacy state files carry only
# last_game_id — treated as NO watermark (migrate below, never fire).
LAST_TOTAL=""
if [ -f "$STATE_FILE" ]; then
    LAST_TOTAL=$(jq -r '.settled_total // ""' "$STATE_FILE" 2>/dev/null || echo "")
fi

# Total settled games (all-time count — the monotonic watermark).
RESULT=$("$PY_BIN" - <<PYEOF 2>>"$LOG" || echo '{"status":"pg_error"}'
import json

try:
    from sibyl.db import get_db

    with get_db().get_connection() as c, c.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM mlb_games WHERE home_score IS NOT NULL",
        )
        (total,) = cur.fetchone()
        print(json.dumps({"status": "ok", "settled_total": int(total)}))
except Exception as exc:
    print(json.dumps({"status": "pg_error", "error": str(exc)}))
PYEOF
)

log "query: $RESULT"

STATUS=$(echo "$RESULT" | "$PY_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("status",""))' 2>/dev/null || echo "")
# Fail CLOSED on anything but a clean ok: a polluted/empty RESULT must
# never fall through to TOTAL=0 (that would read as a count shrink and
# re-anchor the watermark to zero — the panel-flagged mega-fire path).
if [ "$STATUS" != "ok" ]; then
    log "probe not ok (status='$STATUS') — exiting without touching the watermark"
    exit 2
fi

TOTAL=$(echo "$RESULT" | "$PY_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("settled_total", 0))' 2>/dev/null || echo 0)
case "$TOTAL" in
    ''|*[!0-9]*)
        log "probe returned non-numeric settled_total '$TOTAL' — exiting"
        exit 2 ;;
esac
if [ "$TOTAL" -eq 0 ] && [ -n "$LAST_TOTAL" ] && [ "$LAST_TOTAL" -gt 0 ]; then
    log "probe returned settled_total=0 with watermark $LAST_TOTAL — refusing to re-anchor to zero"
    exit 2
fi

if [ -z "$LAST_TOTAL" ]; then
    log "sentinel migrate: no settled_total watermark (fresh or legacy game_id state) — anchoring at $TOTAL without firing"
    write_state "$TOTAL" migrated 0
    exit 0
fi

N_NEW=$(( TOTAL - LAST_TOTAL ))
if [ "$N_NEW" -lt 0 ]; then
    log "watermark reset: settled_total shrank ($LAST_TOTAL -> $TOTAL; season re-ingest) — re-anchoring without firing"
    write_state "$TOTAL" reanchored 0
    exit 0
fi

MAX_BATCH_GAMES=200  # >> any real slate; a bigger delta = re-ingest echo
if [ "$N_NEW" -gt "$MAX_BATCH_GAMES" ]; then
    log "watermark jump: $N_NEW new settled games (> $MAX_BATCH_GAMES) — re-ingest echo, re-anchoring without firing"
    write_state "$TOTAL" reanchored 0
    exit 0
fi

if [ "$N_NEW" -lt "$MIN_NEW_GAMES" ]; then
    log "no-op: $N_NEW new settled games (threshold $MIN_NEW_GAMES)"
    exit 0
fi

log "$N_NEW new games settled (total $LAST_TOTAL -> $TOTAL); dispatching MLB retrain to $NEW_MODEL_DIR"
mkdir -p "$NEW_MODEL_DIR"

if [ "${DRY_RUN:-0}" = "1" ]; then
    log "DRY_RUN=1: skipping retrain"
    OUTCOME=dry_run
    SUMMARY="DRY_RUN — would have invoked: sibyl train mlb"
elif "$SIBYL_BIN" train mlb --output "$NEW_MODEL_DIR" 2>&1 | tee -a "$LOG"; then
    OUTCOME=ok
    SUMMARY=$(grep -E "AUC|Brier|accuracy|Saved|Registered" "$LOG" | tail -5)
else
    OUTCOME=fail
    SUMMARY=$(tail -20 "$LOG")
fi

if [ "$OUTCOME" = fail ]; then
    # Hold the watermark back: the batch retries next hour (bounded by
    # the hourly timer; the FAILED notify below keeps it observable).
    write_state "$LAST_TOTAL" "$OUTCOME" "$N_NEW"
else
    write_state "$TOTAL" "$OUTCOME" "$N_NEW"
fi

if [ "$OUTCOME" = fail ]; then
    notify "sibyl mlb retrain FAILED" "Tail:\n\`\`\`\n$SUMMARY\n\`\`\`"
    exit 1
fi
[ "$OUTCOME" = dry_run ] && exit 0
notify "sibyl mlb retrained" "$N_NEW games settled, triggered $(date -u +%FT%TZ).\n\`\`\`\n$SUMMARY\n\`\`\`"
exit 0

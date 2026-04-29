#!/usr/bin/env bash
# NHL retrain trigger — fires when newly-completed games land.
#
# Mirrors retrain_mlb_on_completion.sh but uses nhl_games schema. NHL
# game_state column distinguishes settled (FINAL) from in-progress games
# more cleanly than MLB; we also require home_score IS NOT NULL as a
# belt-and-suspenders check.
#
# Schedule via systemd timer: every 1h during NHL season.
#
# Exit codes match retrain_mlb_on_completion.sh.

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"
STATE_DIR=/home/sibyl/claude-routines/state
STATE_FILE="$STATE_DIR/nhl_last_trigger.json"
LOG_DIR=/home/sibyl/claude-routines/logs
LOG="$LOG_DIR/retrain-nhl-trigger.log"
NEW_MODEL_DIR="$REPO/models/nhl_$(date -u +%Y%m%d)"
MIN_NEW_GAMES=8  # ≥8 settled games (≈ a typical NHL slate)

mkdir -p "$STATE_DIR" "$LOG_DIR"

# shellcheck disable=SC1091
set -a; source /etc/sibyl/env 2>/dev/null; set +a
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source "$REPO/scripts/lib/telegram_notify.sh" 2>/dev/null || true

log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }
notify() { command -v telegram_notify >/dev/null && telegram_notify "$1" "$2" || true; }

LAST_GAME_ID=""
if [ -f "$STATE_FILE" ]; then
    LAST_GAME_ID=$(jq -r '.last_game_id // ""' "$STATE_FILE" 2>/dev/null || echo "")
fi

RESULT=$("$PY_BIN" - <<PYEOF 2>&1 || echo '{"status":"pg_error"}'
import json
from sibyl.db import get_db

last = "${LAST_GAME_ID}"
try:
    with get_db().get_connection() as c, c.cursor() as cur:
        # NHL: game_state column tracks FINAL/LIVE/SCHEDULED. Belt-and-
        # suspenders: also require home_score IS NOT NULL because some
        # rows have game_state='FINAL' set during ingest before scores
        # backfill.
        if last:
            cur.execute(
                "SELECT count(*), max(game_id) FROM nhl_games "
                "WHERE home_score IS NOT NULL "
                "  AND COALESCE(game_state, 'FINAL') IN ('FINAL', 'OFF') "
                "  AND game_id > %s",
                (last,),
            )
        else:
            cur.execute(
                "SELECT count(*), max(game_id) FROM nhl_games "
                "WHERE home_score IS NOT NULL "
                "  AND COALESCE(game_state, 'FINAL') IN ('FINAL', 'OFF')",
            )
        n_new, latest = cur.fetchone()
        print(json.dumps({
            "status": "ok",
            "n_new_games": n_new,
            "latest_game_id": str(latest) if latest else "",
            "last_seen_game_id": last,
        }))
except Exception as exc:
    print(json.dumps({"status": "pg_error", "error": str(exc)}))
PYEOF
)

log "query: $RESULT"
STATUS=$(echo "$RESULT" | "$PY_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("status",""))' 2>/dev/null || echo "")
if [ "$STATUS" = "pg_error" ]; then exit 2; fi

N_NEW=$(echo "$RESULT" | "$PY_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("n_new_games", 0))' 2>/dev/null || echo 0)
LATEST_ID=$(echo "$RESULT" | "$PY_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("latest_game_id", ""))' 2>/dev/null || echo "")

if [ "$N_NEW" -lt "$MIN_NEW_GAMES" ]; then
    log "no-op: $N_NEW new settled games (threshold $MIN_NEW_GAMES)"
    exit 0
fi

log "$N_NEW new games settled since $LAST_GAME_ID; dispatching NHL retrain to $NEW_MODEL_DIR"
mkdir -p "$NEW_MODEL_DIR"

if [ "${DRY_RUN:-0}" = "1" ]; then
    OUTCOME=dry_run; SUMMARY="DRY_RUN — would have invoked: sibyl train nhl"
elif "$SIBYL_BIN" train nhl --output "$NEW_MODEL_DIR" 2>&1 | tee -a "$LOG"; then
    OUTCOME=ok; SUMMARY=$(grep -E "AUC|Brier|accuracy|Saved|Registered" "$LOG" | tail -5)
else
    OUTCOME=fail; SUMMARY=$(tail -20 "$LOG")
fi

TRIGGERED_AT=$(date -u +%FT%TZ)
jq -n --arg lid "$LATEST_ID" --arg t "$TRIGGERED_AT" --arg o "$OUTCOME" --argjson n "$N_NEW" \
    '{last_game_id: $lid, triggered_at: $t, last_outcome: $o, n_games_in_batch: $n}' > "$STATE_FILE"

if [ "$OUTCOME" = fail ]; then notify "sibyl nhl retrain FAILED" "Tail:\n\`\`\`\n$SUMMARY\n\`\`\`"; exit 1; fi
[ "$OUTCOME" = dry_run ] && exit 0
notify "sibyl nhl retrained" "$N_NEW games settled, triggered $TRIGGERED_AT.\n\`\`\`\n$SUMMARY\n\`\`\`"
exit 0

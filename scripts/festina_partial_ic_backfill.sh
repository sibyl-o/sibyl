#!/usr/bin/env bash
# Festina partial-IC backfill — 30-day horizon observability.
#
# Companion to scripts/festina_source_stats_on_cohort_mature.sh (90-day
# authoritative cohort). The 90d job won't fire until 2026-07-19 at the
# earliest (oldest festina_run is 2026-04-19). This script runs daily
# at a 30d horizon so the dashboard, autofit warm-start, and v7
# revalidation gate have *some* live IC ground truth before the
# authoritative cohort matures.
#
# Writes into festina_source_stats with horizon_days=30 (PK is
# (source, horizon_days) post-migration 016) so the 90d job's rows
# are not overwritten when it does eventually fire.
#
# Polled by openclaw cron daily; sibyl-festina-partial-ic-backfill
# systemd unit also fires it at 02:30 UTC.
#
# Exit codes:
#   0  no-op (no run is yet 30d old) OR backfill ran successfully
#   1  cohort matured but backfill failed
#   2  PG unreachable / query error (transient)

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"
STATE_DIR=/home/sibyl/claude-routines/state
STATE_FILE="$STATE_DIR/festina_partial_ic_last.json"
LOG_DIR=/home/sibyl/claude-routines/logs
LOG="$LOG_DIR/festina-partial-ic-backfill.log"
JSONL_DIR="$REPO/data/festina/autofit_observations_30d"

mkdir -p "$STATE_DIR" "$LOG_DIR" "$JSONL_DIR"

# shellcheck disable=SC1091
set -a; source /etc/sibyl/env 2>/dev/null; set +a
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source "$REPO/scripts/lib/telegram_notify.sh" 2>/dev/null || true

log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }
notify() {
    if command -v telegram_notify >/dev/null 2>&1; then
        telegram_notify "$1" "$2" || true
    fi
}

HORIZON_DAYS="${FESTINA_PARTIAL_HORIZON_DAYS:-30}"

# Ask PG: oldest festina_run that's >=HORIZON_DAYS old.
QUERY_RESULT=$("$PY_BIN" - <<PYEOF 2>&1 || true
from sibyl.db import get_db
import json, sys
from datetime import datetime, UTC, timedelta

cutoff = datetime.now(UTC) - timedelta(days=$HORIZON_DAYS)
try:
    with get_db().get_connection() as c, c.cursor() as cur:
        cur.execute(
            "SELECT run_id, run_at FROM festina_runs "
            "WHERE run_at <= %s ORDER BY run_at ASC LIMIT 1",
            (cutoff,),
        )
        oldest = cur.fetchone()
        if not oldest:
            print(json.dumps({"status": "no_mature_cohort"}))
            sys.exit(0)
        oldest_run_id, oldest_at = oldest
        # Was a $HORIZON_DAYS-horizon stats refresh already done that
        # covers this run?
        cur.execute(
            "SELECT max(refit_at) FROM festina_source_stats "
            "WHERE horizon_days = %s",
            ($HORIZON_DAYS,),
        )
        row = cur.fetchone()
        last_refit = row[0] if row else None
        if last_refit is not None and last_refit > oldest_at:
            print(json.dumps({"status": "already_covered",
                              "oldest_run_id": oldest_run_id,
                              "oldest_at": oldest_at.isoformat(),
                              "last_refit": last_refit.isoformat()}))
            sys.exit(0)
        print(json.dumps({
            "status": "mature_cohort_pending",
            "oldest_run_id": oldest_run_id,
            "oldest_at": oldest_at.isoformat(),
            "last_refit": last_refit.isoformat() if last_refit else None,
        }))
except Exception as exc:
    print(json.dumps({"status": "pg_error", "error": str(exc)}))
    sys.exit(2)
PYEOF
)

PYEXIT=$?
log "horizon=${HORIZON_DAYS}d pg query result: $QUERY_RESULT"

if [ "$PYEXIT" = "2" ]; then
    exit 2
fi

STATUS=$(echo "$QUERY_RESULT" | "$PY_BIN" -c 'import json,sys; print(json.loads(sys.stdin.read()).get("status",""))' 2>/dev/null || echo "")

case "$STATUS" in
    no_mature_cohort|already_covered)
        log "no-op: $STATUS"
        exit 0
        ;;
    mature_cohort_pending)
        log "mature ${HORIZON_DAYS}d cohort detected; running partial-IC backfill"
        ;;
    *)
        log "unexpected status '$STATUS' — treating as transient"
        exit 2
        ;;
esac

END=$(date -u +%F)
START=$("$PY_BIN" -c '
import json, sys
from datetime import datetime, timedelta
data = json.loads("""'"$QUERY_RESULT"'""")
when = datetime.fromisoformat(data["oldest_at"].replace("Z","+00:00"))
print((when - timedelta(days=7)).date().isoformat())
')

OUT="$JSONL_DIR/observations_${START}_to_${END}_h${HORIZON_DAYS}d.jsonl"
log "backfill window: $START -> $END horizon=${HORIZON_DAYS}d (output: $OUT)"

if "$SIBYL_BIN" festina backfill-autofit \
        --start "$START" --end "$END" \
        --horizon-days "$HORIZON_DAYS" \
        --output "$OUT" 2>&1 | tee -a "$LOG"; then
    log "backfill JSONL produced ok"
else
    log "ERROR: backfill-autofit failed"
    notify "sibyl festina partial-IC backfill FAILED (${HORIZON_DAYS}d)" "$(tail -20 "$LOG")"
    exit 1
fi

if "$SIBYL_BIN" festina weights \
        --autofit "$OUT" \
        --persist-stats \
        --horizon-days "$HORIZON_DAYS" 2>&1 | tee -a "$LOG"; then
    log "${HORIZON_DAYS}d stats persisted"
else
    log "ERROR: weights --persist-stats failed"
    notify "sibyl festina partial-IC persist FAILED (${HORIZON_DAYS}d)" "$(tail -20 "$LOG")"
    exit 1
fi

TRIGGERED_AT=$(date -u +%FT%TZ)
echo "$QUERY_RESULT" | "$PY_BIN" -c '
import json, sys
data = json.loads(sys.stdin.read())
data["triggered_at"] = "'"$TRIGGERED_AT"'"
data["horizon_days"] = '"$HORIZON_DAYS"'
data["last_outcome"] = "ok"
print(json.dumps(data))
' > "$STATE_FILE"

SUMMARY=$(grep -E "Source IC|n_obs|mean_ic|Persisted" "$LOG" | tail -10)
notify "sibyl festina partial-IC stats refreshed (${HORIZON_DAYS}d)" \
    "Triggered $TRIGGERED_AT, window $START -> $END."$'\n'"\`\`\`"$'\n'"$SUMMARY"$'\n'"\`\`\`"
log "complete"
exit 0

#!/usr/bin/env bash
# Festina source-stats partial-IC backfill — 30d cold-start companion
# to scripts/festina_source_stats_on_cohort_mature.sh.
#
# The authoritative cohort-mature trigger uses a 90-day cutoff (per the
# methodology doc). With festina_runs starting 2026-04-19, that means
# the first authoritative fire is 2026-07-19 — 70+ days of empty stats.
#
# This script runs in parallel using a 30d cutoff so the empirical IC
# table has *something* during the cold-start window. Rows land at
# horizon_days=30 (migration 017 composite PK), so they coexist with
# the 90d row produced by the authoritative job and don't overwrite it.
#
# Polled by systemd timer daily.
#
# Exit codes:
#   0  no-op (no mature 30d cohort) OR backfill ran successfully
#   1  cohort matured but backfill failed
#   2  PG unreachable / query error (transient)

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"
STATE_DIR=/home/sibyl/claude-routines/state
STATE_FILE="$STATE_DIR/festina_partial_ic_last.json"
LOG_DIR=/home/sibyl/claude-routines/logs
LOG="$LOG_DIR/festina-partial-ic-trigger.log"
JSONL_DIR="$REPO/data/festina/autofit_observations_30d"
HORIZON_DAYS=30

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

# Mature cohort = oldest festina_run on the post-30d-cutoff side that
# isn't already represented in a `horizon_days=30` snapshot.
QUERY_RESULT=$("$PY_BIN" - <<'PYEOF' 2>&1 || true
from sibyl.db import get_db
import json, sys
from datetime import datetime, UTC, timedelta

cutoff = datetime.now(UTC) - timedelta(days=30)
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

        # Already covered if the 30d-horizon snapshot's most recent
        # refit_at is past this run.
        cur.execute(
            "SELECT max(refit_at) FROM festina_source_stats "
            "WHERE horizon_days = 30"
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
log "pg query result: $QUERY_RESULT"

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
        log "mature 30d cohort detected; running partial-IC backfill"
        ;;
    *)
        log "unexpected status '$STATUS' — treating as transient"
        exit 2
        ;;
esac

END=$(date -u +%F)
START=$("$PY_BIN" -c '
import json, sys
from datetime import datetime, UTC, timedelta
data = json.loads("""'"$QUERY_RESULT"'""")
when = datetime.fromisoformat(data["oldest_at"].replace("Z","+00:00"))
print((when - timedelta(days=7)).date().isoformat())
')

OUT="$JSONL_DIR/observations_${START}_to_${END}_h${HORIZON_DAYS}.jsonl"
log "partial-IC backfill window: $START -> $END (horizon=${HORIZON_DAYS}d, output: $OUT)"

if "$SIBYL_BIN" festina backfill-autofit \
        --start "$START" --end "$END" \
        --horizon-days "$HORIZON_DAYS" \
        --output "$OUT" 2>&1 | tee -a "$LOG"; then
    log "backfill JSONL produced ok"
else
    log "ERROR: backfill-autofit failed"
    notify "sibyl festina partial-IC backfill FAILED" "$(tail -20 "$LOG")"
    exit 1
fi

# Persist into festina_source_stats with horizon_days=30 — coexists
# with the authoritative 90d row.
if "$SIBYL_BIN" festina weights --autofit "$OUT" \
        --persist-stats --horizon "$HORIZON_DAYS" 2>&1 | tee -a "$LOG"; then
    log "30d partial-IC stats persisted"
else
    log "ERROR: weights --persist-stats (horizon=30) failed"
    notify "sibyl festina partial-IC persist FAILED" "$(tail -20 "$LOG")"
    exit 1
fi

TRIGGERED_AT=$(date -u +%FT%TZ)
echo "$QUERY_RESULT" | "$PY_BIN" -c '
import json, sys
data = json.loads(sys.stdin.read())
data["triggered_at"] = "'"$TRIGGERED_AT"'"
data["last_outcome"] = "ok"
data["horizon_days"] = '"$HORIZON_DAYS"'
print(json.dumps(data))
' > "$STATE_FILE"

SUMMARY=$(grep -E "Source IC|n_obs|mean_ic|persist|Persisted" "$LOG" | tail -10)
notify "sibyl festina 30d partial-IC refreshed" \
    "Cohort matured at $TRIGGERED_AT, backfill window $START -> $END (horizon=${HORIZON_DAYS}d)."$'\n'"\`\`\`"$'\n'"$SUMMARY"$'\n'"\`\`\`"
log "complete"
exit 0

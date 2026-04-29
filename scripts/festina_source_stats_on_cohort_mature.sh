#!/usr/bin/env bash
# Festina source-stats backfill — fires when a new run cohort matures.
#
# A "cohort" is a `festina_runs` row whose run_at is ≥90 days old AND has
# never been included in a `festina_source_stats` snapshot. Once a cohort
# matures we have ≥90d of forward returns for every observation in the run,
# so `backfill-autofit` can join run scores to realized excess returns and
# `festina weights --autofit --persist-stats` can update the empirical IC
# table.
#
# Without this trigger the stats table stays empty (as it has been since
# 2026-04-12) and the composite uses configured priors only — discovered
# during the 04-28 system-status investigation.
#
# Polled by openclaw cron daily.
#
# Exit codes:
#   0  no-op (no mature cohort) OR backfill ran successfully
#   1  cohort matured but backfill failed
#   2  PG unreachable / query error (transient)

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
PY_BIN="$REPO/.venv/bin/python"
STATE_DIR=/home/sibyl/claude-routines/state
STATE_FILE="$STATE_DIR/festina_cohort_last.json"
LOG_DIR=/home/sibyl/claude-routines/logs
LOG="$LOG_DIR/festina-cohort-trigger.log"
JSONL_DIR="$REPO/data/festina/autofit_observations"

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

# Ask PG for the OLDEST run that's still on the post-mature side of the
# 90d cutoff and isn't already represented in a stats snapshot for ANY of
# the configured sources. The query returns one row per (run_id, oldest
# matured timestamp) — we run backfill against the [oldest..now] window.
QUERY_RESULT=$("$PY_BIN" - <<'PYEOF' 2>&1 || true
from sibyl.db import get_db
import json, sys
from datetime import datetime, UTC, timedelta

cutoff = datetime.now(UTC) - timedelta(days=90)
try:
    with get_db().get_connection() as c, c.cursor() as cur:
        # Earliest run on the matured side. If none exist we exit no-op.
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

        # Have we already backfilled including this run? Check the most
        # recent festina_source_stats refit_at — if it covers this run's
        # date or later, we're up-to-date.
        cur.execute(
            "SELECT max(refit_at) FROM festina_source_stats"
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

# Treat pg_error as transient (exit 2). Caller — openclaw cron agent —
# treats 2 as silent like 0 so a flaky DB doesn't spam Telegram.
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
        log "mature cohort detected; running backfill"
        ;;
    *)
        log "unexpected status '$STATUS' — treating as transient"
        exit 2
        ;;
esac

# Window: from earliest (e.g., the very first festina_run) to today.
# backfill-autofit is idempotent — overwrites the JSONL — so no harm in
# re-running over the full window each time a new cohort matures.
END=$(date -u +%F)
START=$("$PY_BIN" -c '
import json, sys
from datetime import datetime, UTC, timedelta
data = json.loads("""'"$QUERY_RESULT"'""")
when = datetime.fromisoformat(data["oldest_at"].replace("Z","+00:00"))
# Start from a week before the oldest run so the JSONL covers cleanly.
print((when - timedelta(days=7)).date().isoformat())
')

OUT="$JSONL_DIR/observations_${START}_to_${END}.jsonl"
log "backfill window: $START -> $END (output: $OUT)"

if "$SIBYL_BIN" festina backfill-autofit \
        --start "$START" --end "$END" --output "$OUT" 2>&1 | tee -a "$LOG"; then
    log "backfill JSONL produced ok"
else
    log "ERROR: backfill-autofit failed"
    notify "sibyl festina cohort backfill FAILED" "$(tail -20 "$LOG")"
    exit 1
fi

# Persist into festina_source_stats so 06-online-learning-eval picks it up.
if "$SIBYL_BIN" festina weights --autofit "$OUT" --persist-stats 2>&1 | tee -a "$LOG"; then
    log "stats persisted"
else
    log "ERROR: weights --persist-stats failed"
    notify "sibyl festina cohort persist FAILED" "$(tail -20 "$LOG")"
    exit 1
fi

# State + telegram success.
TRIGGERED_AT=$(date -u +%FT%TZ)
echo "$QUERY_RESULT" | "$PY_BIN" -c '
import json, sys
data = json.loads(sys.stdin.read())
data["triggered_at"] = "'"$TRIGGERED_AT"'"
data["last_outcome"] = "ok"
print(json.dumps(data))
' > "$STATE_FILE"

SUMMARY=$(grep -E "Source IC|n_obs|mean_ic|persist" "$LOG" | tail -10)
notify "sibyl festina source-stats refreshed" \
    "Cohort matured at $TRIGGERED_AT, backfill window $START -> $END."$'\n'"\`\`\`"$'\n'"$SUMMARY"$'\n'"\`\`\`"
log "complete"
exit 0

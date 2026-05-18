#!/usr/bin/env bash
# Monthly borg restore drill (A4, v1.0 GA).
#
# docs/runbooks/restore-from-backup.md §1 says "Quarterly drill (REQUIRED —
# untested backups aren't backups)" but the steps were never automated, so
# they never ran. This script automates §1 against a throwaway database
# named `sibyl_drill` and writes a lessons row with the outcome.
#
# Triggered by deploy/systemd-user/sibyl-borg-restore-drill.timer (second
# Sunday of every month at 04:00 UTC — avoids the daily backup window
# at 03:30).
#
# Safe re-run: every step targets a throwaway container/path and is
# torn down before exit.

set -uo pipefail

REPO=/home/sibyl/sibyl
DRILL_DATE=$(date -u +%F)
DRILL_DIR=/tmp/borg-drill-$DRILL_DATE
DRILL_CONTAINER=pg-drill-$DRILL_DATE
LOGFILE=/home/sibyl/claude-routines/logs/borg-drill-$DRILL_DATE.log

mkdir -p "$(dirname "$LOGFILE")"
exec > >(tee -a "$LOGFILE") 2>&1

echo "════════════════════════════════════════════════════════════════"
echo "Borg restore drill — $DRILL_DATE"
echo "════════════════════════════════════════════════════════════════"

cd "$REPO"

# ─── 0. Pull lessons-emit helper + sibyl bin path ──────────────────────────
# shellcheck disable=SC1091
source deploy/claude-routines/_lib_lessons.sh
ROUTINE=borg-restore-drill
LESSON_DOMAIN=infra

# Track outcome via STATUS for the final lessons row.
STATUS="passed"
FAIL_REASON=""

cleanup() {
    set +e
    echo
    echo "── cleanup ──"
    docker rm -f "$DRILL_CONTAINER" 2>/dev/null
    rm -rf "$DRILL_DIR"
    if [ "$STATUS" = "passed" ]; then
        ROUTINE_SUMMARY="$ROUTINE $DRILL_DATE: restore drill passed"
        ROUTINE_DETAIL_JSON=$(jq -nc \
            --arg date "$DRILL_DATE" \
            --arg log "$LOGFILE" \
            '{date: $date, log: $log, outcome: "passed"}')
        emit_lesson_generic backup_drill_passed "$ROUTINE_SUMMARY" "$ROUTINE_DETAIL_JSON" "$LESSON_DOMAIN"
    else
        ROUTINE_SUMMARY="$ROUTINE $DRILL_DATE: FAILED — $FAIL_REASON"
        ROUTINE_DETAIL_JSON=$(jq -nc \
            --arg date "$DRILL_DATE" \
            --arg log "$LOGFILE" \
            --arg reason "$FAIL_REASON" \
            '{date: $date, log: $log, outcome: "failed", reason: $reason}')
        emit_lesson_generic backup_drill_failed "$ROUTINE_SUMMARY" "$ROUTINE_DETAIL_JSON" "$LESSON_DOMAIN"
    fi
}
trap cleanup EXIT

# ─── 1. Sanity ─────────────────────────────────────────────────────────────
for bin in borg jq docker; do
    if ! command -v "$bin" >/dev/null 2>&1; then
        STATUS="failed"
        FAIL_REASON="$bin not installed"
        echo "✗ $bin not on PATH; aborting"
        exit 1
    fi
done
echo "✓ tools available: borg, jq, docker"

if [ ! -r /etc/sibyl/borg.env ]; then
    STATUS="failed"
    FAIL_REASON="/etc/sibyl/borg.env unreadable"
    echo "✗ /etc/sibyl/borg.env not readable; aborting"
    exit 1
fi
# shellcheck disable=SC1091
set -a; source /etc/sibyl/borg.env; set +a
echo "✓ borg env loaded (repo=$BORG_REPO)"

# ─── 2. Pick latest archive ────────────────────────────────────────────────
LAST=$(borg list --short --last 1 2>&1 | tail -1)
if [ -z "$LAST" ]; then
    STATUS="failed"
    FAIL_REASON="no archives in borg repo"
    echo "✗ no archives found"
    exit 1
fi
echo "✓ latest archive: $LAST"

# ─── 3. Verify archive checksum ────────────────────────────────────────────
echo
echo "── verifying archive integrity ──"
if ! borg check --verify-data "::$LAST" 2>&1; then
    STATUS="failed"
    FAIL_REASON="borg check --verify-data failed for $LAST"
    echo "✗ borg check failed"
    exit 1
fi
echo "✓ archive verified"

# ─── 4. Extract pg_dump into throwaway dir ─────────────────────────────────
echo
echo "── extracting archive ──"
mkdir -p "$DRILL_DIR"
cd "$DRILL_DIR"
if ! borg extract --pattern '+home/sibyl/backups/pg_dump_*.sql.gz' "::$LAST" 2>&1; then
    STATUS="failed"
    FAIL_REASON="borg extract failed"
    cd "$REPO"
    exit 1
fi
DUMP=$(find . -name "pg_dump_*.sql.gz" -type f | head -1)
if [ -z "$DUMP" ]; then
    STATUS="failed"
    FAIL_REASON="no pg_dump_*.sql.gz inside archive"
    cd "$REPO"
    exit 1
fi
echo "✓ extracted: $DUMP ($(du -h "$DUMP" | awk '{print $1}'))"
cd "$REPO"

# ─── 5. Spin throwaway postgres + restore schema ───────────────────────────
echo
echo "── starting throwaway postgres container ──"
docker run -d --rm --name "$DRILL_CONTAINER" \
    -e POSTGRES_USER=postgres \
    -e POSTGRES_PASSWORD=drill \
    -e POSTGRES_DB=sibyl_drill \
    timescale/timescaledb:latest-pg16 >/dev/null

# Wait up to 30s for ready
for i in $(seq 1 30); do
    if docker exec "$DRILL_CONTAINER" pg_isready -U postgres >/dev/null 2>&1; then
        echo "✓ postgres ready after ${i}s"
        break
    fi
    sleep 1
done

if ! docker exec "$DRILL_CONTAINER" pg_isready -U postgres >/dev/null 2>&1; then
    STATUS="failed"
    FAIL_REASON="throwaway postgres never became ready"
    exit 1
fi

# Restore schema-only — full data restore would take too long for a
# monthly drill and isn't what we're testing (we're testing that the
# dump is restorable + the schema is well-formed).
echo
echo "── restoring schema ──"
if ! gunzip -c "$DRILL_DIR/$DUMP" | docker exec -i "$DRILL_CONTAINER" \
        psql -U postgres -d sibyl_drill -v ON_ERROR_STOP=1 >/dev/null 2>&1; then
    STATUS="failed"
    FAIL_REASON="pg_restore exited non-zero"
    exit 1
fi
echo "✓ schema restored into sibyl_drill"

# ─── 6. Sentinel queries — does the restored DB look right? ────────────────
echo
echo "── sentinel queries ──"
QUERIES=(
    "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public'"
    "SELECT COUNT(*) FROM sibyl_events"
    "SELECT COUNT(*) FROM lessons"
)
EXPECT_NONZERO=(true false false)  # only first guaranteed nonzero — others may be empty in fresh restores

for i in "${!QUERIES[@]}"; do
    Q="${QUERIES[$i]}"
    RESULT=$(docker exec "$DRILL_CONTAINER" psql -U postgres -d sibyl_drill \
        -tA -c "$Q" 2>&1 || echo "ERROR")
    echo "    $Q → $RESULT"
    if [ "$RESULT" = "ERROR" ]; then
        STATUS="failed"
        FAIL_REASON="sentinel query errored: $Q"
        exit 1
    fi
    if "${EXPECT_NONZERO[$i]}" && [ "$RESULT" = "0" ]; then
        STATUS="failed"
        FAIL_REASON="sentinel query returned 0 (expected >0): $Q"
        exit 1
    fi
done
echo "✓ sentinel queries passed"

# ─── 7. Done ───────────────────────────────────────────────────────────────
echo
echo "════════════════════════════════════════════════════════════════"
echo "Drill PASSED — $DRILL_DATE"
echo "Archive: $LAST"
echo "Log:     $LOGFILE"
echo "════════════════════════════════════════════════════════════════"
exit 0

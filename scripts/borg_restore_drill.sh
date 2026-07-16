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

# Test/portability seams — every one defaults to the production hardcode, so a
# systemd run (which sets none of these) is byte-identical. SIBYL_DRILL_REPO is
# the checkout that `cd` + the _lib_lessons.sh source target; SIBYL_DRILL_HOME
# is the scratch/log root (DRILL_DIR + LOGFILE hang off it); SIBYL_BORG_ENV is
# the borg env file (mirrors scripts/borg_backup.sh). These let the hermetic
# unit test (tests/unit/scripts/test_borg_restore_drill_shell.py) drive the
# verdict logic without touching /home/sibyl, /etc, or a real borg/docker.
REPO="${SIBYL_DRILL_REPO:-/home/sibyl/sibyl}"
DRILL_HOME="${SIBYL_DRILL_HOME:-/home/sibyl}"
BORG_ENV_FILE="${SIBYL_BORG_ENV:-/etc/sibyl/borg.env}"
DRILL_DATE=$(date -u +%F)
# BORG_DRILL_TAG (e.g. "external") suffixes the throwaway dir, container,
# log filename, and lessons rows so the TrueNAS drill and external-USB
# drill can run on the same day without colliding. Empty = canonical
# TrueNAS drill (no suffix, preserves the old log/container names).
TAG="${BORG_DRILL_TAG:-}"
TAG_SFX=""
[ -n "$TAG" ] && TAG_SFX="-$TAG"
# /tmp is a 2.7G partition on gmk; a sibyl archive is ~2.6G original.
# Use /home (790G) to avoid space-exhaustion mid-extract. F12 fix.
DRILL_DIR=$DRILL_HOME/borg-drill-${DRILL_DATE}${TAG_SFX}
DRILL_CONTAINER=pg-drill-${DRILL_DATE}${TAG_SFX}
LOGFILE=$DRILL_HOME/claude-routines/logs/borg-drill-${DRILL_DATE}${TAG_SFX}.log

mkdir -p "$(dirname "$LOGFILE")"
exec > >(tee -a "$LOGFILE") 2>&1

echo "════════════════════════════════════════════════════════════════"
echo "Borg restore drill — $DRILL_DATE"
echo "════════════════════════════════════════════════════════════════"

cd "$REPO"

# ─── 0. Pull lessons-emit helper + sibyl bin path ──────────────────────────
# shellcheck disable=SC1091
source deploy/claude-routines/_lib_lessons.sh
ROUTINE="borg-restore-drill${TAG_SFX}"
LESSON_DOMAIN=infra

# Track outcome via STATUS for the final lessons row.
STATUS="passed"
FAIL_REASON=""

cleanup() {
    rc=$?
    set +e
    # STATUS defaults to "passed", so an UNEXPECTED abort (set -u unbound
    # variable, a failing command outside the guarded ifs) would reach this
    # trap with rc!=0 and still emit a backup_drill_passed lessons row — a
    # false-pass vector (panel catch, 2026-07-12). Fail-closed instead.
    if [ "$rc" -ne 0 ] && [ "$STATUS" = "passed" ]; then
        STATUS="failed"
        FAIL_REASON="unexpected exit (rc=$rc) before an explicit verdict"
    fi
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

if [ ! -r "$BORG_ENV_FILE" ]; then
    STATUS="failed"
    FAIL_REASON="$BORG_ENV_FILE unreadable"
    echo "✗ $BORG_ENV_FILE not readable; aborting"
    exit 1
fi
# Preserve a pre-set BORG_REPO (set by the unit's Environment= override)
# across the source. This lets the external-USB drill point at a
# different repo than the TrueNAS canonical one without forking the
# script. BORG_PASSPHRASE still comes from the file.
PRE_BORG_REPO="${BORG_REPO:-}"
# Preserve BORG_RSH the same way — borg.env carries the TrueNAS deploy key,
# which would clobber the offsite drill's borgbase key + pinned known-hosts
# (same bug class as the BORG_REPO clobber; 2026-07-12).
PRE_BORG_RSH="${BORG_RSH:-}"
# shellcheck disable=SC1091
set -a; source "$BORG_ENV_FILE"; set +a
if [ -n "$PRE_BORG_REPO" ]; then BORG_REPO="$PRE_BORG_REPO"; fi
if [ -n "$PRE_BORG_RSH" ]; then BORG_RSH="$PRE_BORG_RSH"; export BORG_RSH; fi
echo "✓ borg env loaded (repo=$BORG_REPO${TAG:+, tag=$TAG})"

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
# Positional path filter — borg extract treats path args after the
# archive as an include-only filter. The earlier `--pattern '+...'`
# syntax was a no-op because '+' adds to includes but the default is
# "include everything" — so the pattern restricted nothing and we
# extracted the full 2.6G archive. F12 fix.
#
# Path matches scripts/borg_backup.sh's `PG_DUMP_FILE` convention:
#   /tmp/sibyl-pg-dump-<ISO8601>.dump  (custom-format, pg_dump -Fc)
# Inside the borg archive this lands under `tmp/sibyl-pg-dump-*.dump`
# (borg strips the leading slash).
if ! borg extract "::$LAST" 'sh:tmp/sibyl-pg-dump-*.dump' 2>&1; then
    STATUS="failed"
    FAIL_REASON="borg extract failed"
    cd "$REPO"
    exit 1
fi
DUMP=$(find . -name "sibyl-pg-dump-*.dump" -type f | head -1)
if [ -z "$DUMP" ]; then
    STATUS="failed"
    FAIL_REASON="no sibyl-pg-dump-*.dump inside archive"
    cd "$REPO"
    exit 1
fi
echo "✓ extracted: $DUMP ($(du -h "$DUMP" | awk '{print $1}'))"
cd "$REPO"

# ─── 5. Spin throwaway postgres + restore schema ───────────────────────────
echo
echo "── starting throwaway postgres container ──"
# timescale/timescaledb, NOT plain postgres: the production dump is from
# TimescaleDB and restoring it into an extension-less postgres produced
# thousands of catalog errors (3852 on 2026-07-11 — the whole timescale
# internal schema fails), blowing the 100-error sanity ceiling every run.
#
# Prod-faithful image (2026-07-14): restore under the EXACT image the live
# sibyl-db-1 container runs, not the floating latest-pg16 tag. The tag
# advances on every pull while the prod container is de-facto pinned
# (created once, never recreated), so tag-vs-prod skew is structural — on
# 2026-07-14 the drill loaded TimescaleDB 2.28.2 against prod's 2.25.2 dump
# and timescaledb_post_restore() ABORTED at its catalog version check
# ('catalog version mismatch, expected "2.28.2" seen "2.25.2"'): the
# restoring GUC was never reset and background workers never restarted,
# i.e. the drill "passed" on an UNSUPPORTED cross-version restore instead
# of exercising the real recovery path. Timescale's rule: the restore-side
# extension must exactly match the dump's; go newer only via
# ALTER EXTENSION timescaledb UPDATE afterwards. Deriving the image from
# the live prod container cannot skew in either direction; the floating
# tag remains only as a fallback for boxes without a sibyl-db-1.
DRILL_IMAGE=$(docker inspect sibyl-db-1 --format '{{.Image}}' 2>/dev/null || true)
if [ -n "$DRILL_IMAGE" ]; then
    echo "✓ drill image pinned to prod's (sibyl-db-1 → ${DRILL_IMAGE:0:19}…)"
else
    DRILL_IMAGE="timescale/timescaledb:latest-pg16"
    echo "⚠ sibyl-db-1 not found — falling back to floating ${DRILL_IMAGE} (drill may not be prod-faithful)"
fi
docker run -d --rm --name "$DRILL_CONTAINER" \
    -e POSTGRES_USER=postgres \
    -e POSTGRES_PASSWORD=drill \
    -e POSTGRES_DB=sibyl_drill \
    "$DRILL_IMAGE" >/dev/null

# Wait for the REAL server (up to 90s). The postgres/timescale entrypoint
# runs a TEMPORARY server during initdb — listening on the unix socket —
# shuts it down, then starts the final server. pg_isready (and psql)
# succeed against the temp server too, so a bare probe can "pass" right
# before the shutdown window; every later step then hits "database system
# is shutting down" / socket-gone errors. That is exactly how the
# 2026-07-12 drills FALSE-PASSED (restore + all three sentinels failed on
# connection; verdict still said PASSED). Discriminator: the entrypoint
# logs "PostgreSQL init process complete" exactly once, after which the
# final server is the only one left — require that line AND a live query.
# NOTE: the init-complete line only prints when initdb RUNS — true here by
# construction (docker run --rm, no volume mount → fresh PGDATA every drill).
# If a persistent volume is ever added, this gate false-FAILS loudly (never
# false-passes) — replace the discriminator in the same change.
# grep WITHOUT -q: under pipefail, -q exits at first match and can SIGPIPE
# docker logs (rc 141) → the pipeline "fails" despite the match (panel catch).
READY=false
for i in $(seq 1 90); do
    if docker logs "$DRILL_CONTAINER" 2>&1 | grep "PostgreSQL init process complete" >/dev/null \
        && docker exec "$DRILL_CONTAINER" psql -U postgres -d sibyl_drill \
            -tA -c "SELECT 1" >/dev/null 2>&1; then
        echo "✓ postgres (real server, post-init) ready after ${i}s"
        READY=true
        break
    fi
    sleep 1
done

if ! $READY; then
    STATUS="failed"
    FAIL_REASON="throwaway postgres never became ready (init-complete + SELECT 1)"
    exit 1
fi

# Restore — pg_restore for the custom-format dump (pg_dump -Fc). The
# production backup uses -Fc (faster than plain SQL + smaller) so we
# need pg_restore, not psql.
#
# We intentionally DON'T exit on pg_restore non-zero: schema noise — and,
# on the no-sibyl-db-1 fallback image, extension version-skew catalog
# errors — is harmless for the sibyl schema but fatal for the exit code.
# With the drill image pinned to prod's, skew errors should be ~0 on gmk.
# The sentinel queries
# below are the real verdict: if `sibyl_events` is present + populated,
# the dump is restorable for our purposes.
echo
echo "── restoring full dump ──"
# TimescaleDB restore protocol: pre_restore() relaxes the catalog so the
# dump's timescale internals load, post_restore() re-validates. Failures
# here are non-fatal by design (a pre_restore miss just produces the error
# storm the 100-ceiling catches; the sentinel queries are the real verdict)
# but they are LOGGED, not swallowed — a silent setup failure was panel-
# flagged as undebuggable. The init-complete readiness gate above guarantees
# the FINAL server (not initdb's temporary one) is accepting connections.
docker exec "$DRILL_CONTAINER" psql -U postgres -d sibyl_drill \
    -c "CREATE EXTENSION IF NOT EXISTS timescaledb;" >/dev/null \
    || echo "⚠ CREATE EXTENSION timescaledb failed (continuing — ceiling/sentinels decide)"
docker exec "$DRILL_CONTAINER" psql -U postgres -d sibyl_drill \
    -c "SELECT timescaledb_pre_restore();" >/dev/null \
    || echo "⚠ timescaledb_pre_restore() failed (continuing — ceiling/sentinels decide)"
RESTORE_LOG=$(docker exec -i "$DRILL_CONTAINER" \
    pg_restore -U postgres -d sibyl_drill --no-owner --no-acl \
    < "$DRILL_DIR/$DUMP" 2>&1) || true
docker exec "$DRILL_CONTAINER" psql -U postgres -d sibyl_drill \
    -c "SELECT timescaledb_post_restore();" >/dev/null \
    || echo "⚠ timescaledb_post_restore() failed — timescale catalog may be inconsistent in the drill copy"
# A CONNECTION failure (or a truncated/unreadable dump) is categorically
# different from schema noise: it means the restore never ran at all. The
# 2026-07-12 false-pass counted "connection to server ... failed" as ONE
# error — comfortably under the ceiling — and declared the restore fine.
# Anchored to pg_restore's own error prefix; printf (not echo) so a log
# starting with '-' can't be eaten as an echo flag.
if printf '%s\n' "$RESTORE_LOG" | grep -E \
    "^pg_restore: error: (connection to server .* failed|could not connect|could not read from input file|unsupported version)" \
    >/dev/null; then
    STATUS="failed"
    FAIL_REASON="pg_restore could not CONNECT / read the dump — the restore never ran"
    echo "✗ pg_restore hard failure:"
    printf '%s\n' "$RESTORE_LOG" | head -5
    exit 1
fi
restore_errors=$(echo "$RESTORE_LOG" | grep -c "^pg_restore: error" || true)
# Ceiling at 100. With the timescale image + pre/post_restore the expected
# error count is ~0-5 (extension version-skew catalog notes only). The
# ceiling stays where it was — it exists to catch "materially different"
# failures (e.g. the 3852-error extension-less restore of 2026-07-11),
# not to be tuned upward until red turns green.
if [ "$restore_errors" -gt 100 ]; then
    STATUS="failed"
    FAIL_REASON="pg_restore reported $restore_errors errors (sanity ceiling=100)"
    echo "✗ pg_restore: $restore_errors errors"
    echo "$RESTORE_LOG" | grep "^pg_restore: error" | head -10
    exit 1
fi
echo "✓ restored into sibyl_drill (${restore_errors} non-fatal pg_restore notes — timescale-related)"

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
    # Capture the exit code DIRECTLY. The old `$(... || echo "ERROR")`
    # appended ERROR to the captured stderr text, so the `= "ERROR"`
    # equality never matched a real failure — the 2026-07-12 false-pass:
    # all three sentinels errored on connection, verdict said passed.
    if ! RESULT=$(docker exec "$DRILL_CONTAINER" psql -U postgres -d sibyl_drill \
        -tA -c "$Q" 2>&1); then
        echo "    $Q → $RESULT"
        STATUS="failed"
        FAIL_REASON="sentinel query errored: $Q"
        exit 1
    fi
    echo "    $Q → $RESULT"
    # A sentinel COUNT(*) must be a bare integer; anything else (warnings,
    # empty output, connection text that somehow exited 0) is a failure.
    if ! [[ "$RESULT" =~ ^[0-9]+$ ]]; then
        STATUS="failed"
        FAIL_REASON="sentinel returned non-numeric: $Q → $RESULT"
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

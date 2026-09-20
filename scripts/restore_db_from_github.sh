#!/usr/bin/env bash
# One-command restore of a sibyl DB backup release.
#
# Requires: gh, age, psql, pg_restore, sha256sum, a reachable PostgreSQL server,
# and — for a TimescaleDB dump — that the SERVER offers the dump's exact
# TimescaleDB version (the script refuses rather than restore unpinned).
#
# Usage:
#   scripts/restore_db_from_github.sh [backup-YYYY-MM-DD] \
#       [--target-db NAME] [--identity PATH] [--force]
#
#   * no tag        → newest backup-* release
#   * --target-db   → database to create + restore into (default sibyl_restore;
#                     REFUSES the prod DB_NAME without --force)
#   * --identity    → age private key (default ~/.age/sibyl-db-backup.key —
#                     the operator-held key; gmk deliberately does not have it)
#
# TimescaleDB restore contract (panel + Timescale docs — skipping post_restore
# leaves orphaned chunks and broken compression policies):
#   DROP EXTENSION IF EXISTS timescaledb CASCADE   (the image seeds template1,
#                                          so a fresh CREATE DATABASE is already
#                                          carrying the image's NEWEST version)
#   CREATE EXTENSION timescaledb VERSION '<the dump's own version>'
#   SELECT timescaledb_pre_restore()
#   pg_restore --no-owner --no-acl        (single-job: chunk catalogs are
#                                          ordering-sensitive, no -j)
#   SELECT timescaledb_post_restore()
#
# The VERSION pin is load-bearing, not tidiness: post_restore compares the
# installed version against the dump's catalog and refuses on any mismatch,
# aborting the restore and leaving a database with zero chunks at IDENTICAL row
# counts — which a count-comparison drill calls a success (measured 2026-09-20).
# The version is read out of the dump itself, so a backup published before this
# change still restores correctly — PROVIDED the server still offers that exact
# version. If it does not, the script refuses rather than restore unpinned.
#
# NEVER use pg_restore -t on a hypertable — the parent table's data section
# is empty; rows live in _timescaledb_internal chunks (the 2026-07-10 lesson
# this whole system exists because of). Restore fully, then copy tables out.
set -euo pipefail

BACKUP_REPO="${SIBYL_BACKUP_REPO:-sibyl-o/sibyl-db-backups}"
TARGET_DB="sibyl_restore"
IDENTITY="${HOME}/.age/sibyl-db-backup.key"
TAG=""
FORCE=0

while [[ $# -gt 0 ]]; do
    case "$1" in
        --target-db) TARGET_DB="$2"; shift 2 ;;
        --identity)  IDENTITY="$2"; shift 2 ;;
        --force)     FORCE=1; shift ;;
        backup-*)    TAG="$1"; shift ;;
        *) echo "unknown arg: $1" >&2; exit 64 ;;
    esac
done

command -v age >/dev/null || { echo "age not installed" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "gh not authenticated" >&2; exit 1; }
[[ -f "$IDENTITY" ]] || { echo "age identity not found: $IDENTITY (the private key lives with the OPERATOR, not on gmk)" >&2; exit 1; }

if [[ -n "${DB_NAME:-}" && "$TARGET_DB" == "$DB_NAME" && "$FORCE" -ne 1 ]]; then
    echo "REFUSING to restore over the prod database '$DB_NAME' — pass --force if you truly mean it" >&2
    exit 1
fi

if [[ -z "$TAG" ]]; then
    # Explicit max_by(publishedAt) — never trust the CLI's implicit list order
    # (panel). Drafts (partial uploads) are excluded. The --limit window is
    # applied BEFORE max_by, so it must stay comfortably larger than the
    # retention count or the newest release can be excluded from the sort.
    #
    # publishedAt, NOT createdAt: GitHub's release createdAt is the date of the
    # COMMIT the tag points at, not when the release was published. A backup
    # repo's HEAD rarely moves, so every release reports the same createdAt and
    # max_by picks arbitrarily among the ties — silently restoring an old
    # backup. Measured 2026-09-20: backup-2026-09-20 reports
    # createdAt=2026-07-10T21:33:58Z, publishedAt=2026-09-20T04:03:16Z.
    TAG=$(gh release list --repo "$BACKUP_REPO" --limit 200 --json tagName,publishedAt,isDraft \
        --jq '[.[] | select((.tagName | startswith("backup-")) and (.isDraft | not))] | max_by(.publishedAt) | .tagName')
    [[ -n "$TAG" && "$TAG" != "null" ]] || { echo "no backup-* releases found on $BACKUP_REPO" >&2; exit 1; }
fi

WORK_DIR="$(mktemp -d /tmp/sibyl-db-restore.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

echo "[restore] downloading $TAG from $BACKUP_REPO"
gh release download "$TAG" --repo "$BACKUP_REPO" --dir "$WORK_DIR"

echo "[restore] verifying checksums"
(cd "$WORK_DIR" && sha256sum -c manifest_*.sha256)

echo "[restore] decrypting"
DUMP_AGE=$(ls "$WORK_DIR"/sibyl_*.dump.age)
DUMP="${DUMP_AGE%.age}"
age -d -i "$IDENTITY" -o "$DUMP" "$DUMP_AGE"
ROLES_AGE=$(ls "$WORK_DIR"/roles_*.sql.age)
age -d -i "$IDENTITY" -o "${ROLES_AGE%.age}" "$ROLES_AGE"
echo "[restore] roles file decrypted to ${ROLES_AGE%.age} — apply manually on a FRESH box (psql -f), skip if roles already exist"

# ON_ERROR_STOP makes "this statement must succeed" explicit. Measured on
# psql 17.11, a bare `psql -c` already exits 1 on a SQL error (that is why the
# pre-pin run aborted at post_restore rather than continuing) — this pins the
# guarantee instead of depending on that behaviour holding across versions.
PSQL=(psql -v ON_ERROR_STOP=1 -h "${DB_HOST:-127.0.0.1}" -p "${DB_PORT:-5432}" -U "${DB_USER:-sibyl}")
# Only export a password that exists — an empty PGPASSWORD makes libpq try
# "" instead of falling back to trust/peer auth (panel).
if [[ -n "${DB_PASSWORD:-}" ]]; then export PGPASSWORD="$DB_PASSWORD"; fi

echo "[restore] creating $TARGET_DB + TimescaleDB pre-restore"
"${PSQL[@]}" -d postgres -c "CREATE DATABASE ${TARGET_DB}"

# timescaledb_post_restore() demands that the installed extension version match
# the dump's catalog EXACTLY. An unpinned `CREATE EXTENSION timescaledb` installs
# whatever the local image ships, so restoring prod (2.25.2) onto a box running a
# newer image (2.26.0) fails post_restore with "catalog version mismatch" and
# leaves the database in restoring mode with an EMPTY chunk catalog.
#
# What that cost, measured 2026-09-20: the script itself DID abort (psql returns
# non-zero, set -e fires), so this was never a silent script success. What it was
# silent against is a HUMAN: it leaves behind a database whose every row count
# matches prod (odds_history 247956, plays 773093, participation 137271) on zero
# chunks, and the drill this repo documents — compare those counts with prod —
# passes it. The operator who ran it read the counts and called it restored.
#
# The source version travels INSIDE the dump (_timescaledb_catalog.metadata), so
# this works on every backup already published — no backup-side change needed.
# `|| true`: measured, `pg_restore -t` exits 0 when the table is absent (a plain
# dump reaches the next line with SRC_TS_VERSION=''), but that is version-dependent
# and `pipefail` would turn any non-zero into a silent `set -e` abort with stderr
# already sent to /dev/null. DUMP_HAS_TS below is what discriminates, not this status.
# `-n _timescaledb_catalog -t metadata`, NOT `-t _timescaledb_catalog.metadata`:
# pg_restore does not accept a schema-qualified -t and silently matches nothing
# (measured: qualified form returns '', which would fail closed on every valid dump).
# The -n is not cosmetic — bare `-t metadata` would also match a user table.
SRC_TS_VERSION=$(pg_restore -n _timescaledb_catalog -t metadata --data-only -f - "$DUMP" 2>/dev/null \
    | awk -F'\t' '$1 == "timescaledb_version" { print $2; exit }' || true)

# "This is not a TimescaleDB dump" and "we could not read the version out of a
# TimescaleDB dump" must NOT collapse into the same branch: the first is a valid
# reason to skip the flow, the second would silently restore unpinned and
# reinstate the very bug the pin exists to prevent. Ask the dump's TOC directly.
DUMP_HAS_TS=$(pg_restore -l "$DUMP" 2>/dev/null | grep -c 'EXTENSION - timescaledb' || true)
if (( DUMP_HAS_TS > 0 )) && [[ -z "$SRC_TS_VERSION" ]]; then
    echo "[restore] FAILED — this dump carries the timescaledb extension, but its version" >&2
    echo "[restore]   could not be read from _timescaledb_catalog.metadata. Refusing to" >&2
    echo "[restore]   restore unpinned: that path produces matching row counts on zero chunks." >&2
    exit 1
fi

if [[ -n "$SRC_TS_VERSION" ]]; then
    if [[ "$("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT 1 FROM pg_available_extension_versions WHERE name='timescaledb' AND version='${SRC_TS_VERSION}'")" != "1" ]]; then
        echo "[restore] FAILED — this dump needs TimescaleDB ${SRC_TS_VERSION}, which this server does not offer." >&2
        echo "[restore]   available here: $("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT string_agg(version, ', ' ORDER BY version) FROM pg_available_extension_versions WHERE name='timescaledb'")" >&2
        echo "[restore]   fail-closed on purpose: an unpinned restore looks successful and is not." >&2
        exit 1
    fi
    # The TimescaleDB image installs the extension into template1, so the
    # CREATE DATABASE above already inherited the image's NEWEST version —
    # pinning requires dropping that first, not IF NOT EXISTS.
    "${PSQL[@]}" -d "$TARGET_DB" -c "DROP EXTENSION IF EXISTS timescaledb CASCADE"
    "${PSQL[@]}" -d "$TARGET_DB" -c "CREATE EXTENSION timescaledb VERSION '${SRC_TS_VERSION}'"
    echo "[restore] TimescaleDB pinned to the dump's own ${SRC_TS_VERSION}"
    "${PSQL[@]}" -d "$TARGET_DB" -c "SELECT timescaledb_pre_restore()"
else
    echo "[restore] dump carries no timescaledb_version — plain restore, skipping the TimescaleDB flow"
fi

# Single-job by default (safe everywhere; recent TimescaleDB supports -j,
# tune later if restore time matters). pg_restore exits NONZERO on ignorable
# errors, so we tolerate the exit code and gate on the sanity checks below.
# NOT an extension collision: pg_dump emits `CREATE EXTENSION IF NOT EXISTS
# timescaledb WITH SCHEMA public` (verified in the dump), which is a NOTICE and
# is never counted. The measured ignorable error is `unrecognized configuration
# parameter "transaction_timeout"` — a pg_restore 17 client against a pg16 server.
echo "[restore] pg_restore (a small number of ignorable errors is normal — see above)"
set +e
pg_restore -h "${DB_HOST:-127.0.0.1}" -p "${DB_PORT:-5432}" -U "${DB_USER:-sibyl}" \
    -d "$TARGET_DB" --no-owner --no-acl "$DUMP"
RESTORE_RC=$?
set -e
[[ $RESTORE_RC -eq 0 ]] || echo "[restore] pg_restore exit=$RESTORE_RC (ignorable errors present) — verifying content"

if [[ -n "$SRC_TS_VERSION" ]]; then
    "${PSQL[@]}" -d "$TARGET_DB" -c "SELECT timescaledb_post_restore()"
fi

echo "[restore] sanity gate: the restore FAILS unless real content landed"
TABLE_COUNT=$("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public'")
echo "[restore] public tables: $TABLE_COUNT"
if (( TABLE_COUNT < 10 )); then
    echo "[restore] FAILED — only $TABLE_COUNT public tables restored" >&2
    exit 1
fi

# Row counts alone cannot tell a good TimescaleDB restore from a broken one: a
# half-restored database reports IDENTICAL counts while every hypertable has
# zero chunks, so time-range queries degrade to full scans and background jobs
# never run. Gate on the state the row counts cannot see.
if [[ -n "$SRC_TS_VERSION" ]]; then
    TS_RESTORING=$("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT current_setting('timescaledb.restoring')")
    TS_HYPERTABLES=$("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT COUNT(*) FROM _timescaledb_catalog.hypertable")
    TS_CHUNKS=$("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT COUNT(*) FROM _timescaledb_catalog.chunk")
    echo "[restore] timescale: restoring=$TS_RESTORING hypertables=$TS_HYPERTABLES chunks=$TS_CHUNKS"
    if [[ "$TS_RESTORING" != "off" ]]; then
        echo "[restore] FAILED — still in TimescaleDB restoring mode; post_restore did not complete" >&2
        exit 1
    fi
    # `H > 0 && C == 0` would have left a hole at H == 0: if the hypertable
    # catalog COPY is among pg_restore's tolerated errors, the hypertables come
    # back as PLAIN TABLES — 84 public tables, full row counts, restoring=off,
    # H=0, C=0 — and a `H > 0` guard is vacuous on exactly that state. It is the
    # measured 2026-09-20 failure shifted one catalog table over. Require both.
    #
    # Residual accepted here: this is a floor, not an equality check. A partial
    # restore with 1 of 672 chunks still passes. Gating on the dump's own counts
    # is the right answer and is NOT done — a first attempt read 12 hypertables
    # and 681 chunks from a dump whose true counts are 3 and 672, because
    # `pg_restore -t chunk` also matches sibling catalog tables. Left as a
    # follow-up rather than shipped wrong.
    if (( TS_HYPERTABLES < 1 || TS_CHUNKS < 1 )); then
        echo "[restore] FAILED — a TimescaleDB dump must restore both hypertables and chunks;" >&2
        echo "[restore]   got hypertables=$TS_HYPERTABLES chunks=$TS_CHUNKS" >&2
        exit 1
    fi
fi
"${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT 'odds_history rows: ' || COUNT(*) FROM odds_history" || true

echo "[restore] DONE — $TAG restored into $TARGET_DB"

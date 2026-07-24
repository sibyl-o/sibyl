#!/usr/bin/env bash
# One-command restore of a sibyl DB backup release onto any box with gh + age.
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
#   CREATE EXTENSION timescaledb
#   SELECT timescaledb_pre_restore()
#   pg_restore --no-owner --no-acl        (single-job: chunk catalogs are
#                                          ordering-sensitive, no -j)
#   SELECT timescaledb_post_restore()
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
    # Explicit max_by(createdAt) — never trust the CLI's implicit list order
    # (panel). Drafts (partial uploads) are excluded.
    TAG=$(gh release list --repo "$BACKUP_REPO" --limit 50 --json tagName,createdAt,isDraft \
        --jq '[.[] | select((.tagName | startswith("backup-")) and (.isDraft | not))] | max_by(.createdAt) | .tagName')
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

PSQL=(psql -h "${DB_HOST:-127.0.0.1}" -p "${DB_PORT:-5432}" -U "${DB_USER:-sibyl}")
# Only export a password that exists — an empty PGPASSWORD makes libpq try
# "" instead of falling back to trust/peer auth (panel).
if [[ -n "${DB_PASSWORD:-}" ]]; then export PGPASSWORD="$DB_PASSWORD"; fi

echo "[restore] creating $TARGET_DB + TimescaleDB pre-restore"
"${PSQL[@]}" -d postgres -c "CREATE DATABASE ${TARGET_DB}"
"${PSQL[@]}" -d "$TARGET_DB" -c "CREATE EXTENSION IF NOT EXISTS timescaledb"
"${PSQL[@]}" -d "$TARGET_DB" -c "SELECT timescaledb_pre_restore()"

# Single-job by default (safe everywhere; recent TimescaleDB supports -j,
# tune later if restore time matters). pg_restore exits NONZERO on ignorable
# errors — notably the dump's own CREATE EXTENSION colliding with the one we
# just created, which the official TimescaleDB restore flow expects — so we
# tolerate the exit code and gate on the sanity checks below instead.
echo "[restore] pg_restore (errors like 'extension already exists' are expected)"
set +e
pg_restore -h "${DB_HOST:-127.0.0.1}" -p "${DB_PORT:-5432}" -U "${DB_USER:-sibyl}" \
    -d "$TARGET_DB" --no-owner --no-acl "$DUMP"
RESTORE_RC=$?
set -e
[[ $RESTORE_RC -eq 0 ]] || echo "[restore] pg_restore exit=$RESTORE_RC (ignorable errors present) — verifying content"

"${PSQL[@]}" -d "$TARGET_DB" -c "SELECT timescaledb_post_restore()"

echo "[restore] sanity gate: the restore FAILS unless real content landed"
TABLE_COUNT=$("${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public'")
echo "[restore] public tables: $TABLE_COUNT"
if (( TABLE_COUNT < 10 )); then
    echo "[restore] FAILED — only $TABLE_COUNT public tables restored" >&2
    exit 1
fi
"${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT 'odds_history rows: ' || COUNT(*) FROM odds_history" || true

echo "[restore] DONE — $TAG restored into $TARGET_DB"

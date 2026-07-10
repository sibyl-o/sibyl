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

BACKUP_REPO="${SIBYL_BACKUP_REPO:-raold/sibyl-db-backups}"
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
    TAG=$(gh release list --repo "$BACKUP_REPO" --limit 50 --json tagName \
        --jq '[.[] | select(.tagName | startswith("backup-"))][0].tagName')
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
export PGPASSWORD="${DB_PASSWORD:-}"

echo "[restore] creating $TARGET_DB + TimescaleDB pre-restore"
"${PSQL[@]}" -d postgres -c "CREATE DATABASE ${TARGET_DB}"
"${PSQL[@]}" -d "$TARGET_DB" -c "CREATE EXTENSION IF NOT EXISTS timescaledb"
"${PSQL[@]}" -d "$TARGET_DB" -c "SELECT timescaledb_pre_restore()"

echo "[restore] pg_restore (single-job — chunk catalogs are ordering-sensitive)"
pg_restore -h "${DB_HOST:-127.0.0.1}" -p "${DB_PORT:-5432}" -U "${DB_USER:-sibyl}" \
    -d "$TARGET_DB" --no-owner --no-acl "$DUMP"

"${PSQL[@]}" -d "$TARGET_DB" -c "SELECT timescaledb_post_restore()"

echo "[restore] sanity: table count + a known-irreplaceable table"
"${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public'"
"${PSQL[@]}" -d "$TARGET_DB" -Atc "SELECT COUNT(*) FROM odds_history" || true

echo "[restore] DONE — $TAG restored into $TARGET_DB"

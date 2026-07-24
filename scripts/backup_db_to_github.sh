#!/usr/bin/env bash
# Weekly encrypted pg_dump of the sibyl prod DB → GitHub Release assets.
#
# Design (panel-reviewed 2026-07-10, docs/runbooks/db-backup-restore.md):
#   * RELEASE ASSETS, never git LFS — LFS bills every pushed version forever
#     and deleting reclaims nothing; `gh release delete` genuinely reclaims.
#   * ONE full `pg_dump -Fc` — a curated per-table dump is exactly the
#     TimescaleDB selective-restore trap (hypertable parents dump empty; the
#     rows live in _timescaledb_internal chunks).
#   * age-ENCRYPTED with a recipient PUBLIC key — this host can encrypt but
#     never decrypt; the private key lives only with the operator, so a dead
#     or compromised gmk can't take the backups with it.
#   * Assets land in the dedicated repo (nuke-and-recreate-able), scripts
#     live here (versioned, reviewed, deployed by normal git pull).
#   * Retention: 28 days of weeklies + 6 monthly keepers (backup_retention.py).
#
# Environment (from /etc/sibyl/env or the repo .env):
#   DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME  — the prod database
#   AGE_BACKUP_RECIPIENT                          — age public key (encrypt-only)
#   SIBYL_BACKUP_REPO                             — override target repo (default below)
set -euo pipefail

BACKUP_REPO="${SIBYL_BACKUP_REPO:-sibyl-o/sibyl-db-backups}"
REPO_DIR="${SIBYL_REPO_DIR:-/home/sibyl/sibyl}"
LOCK_FILE="/tmp/sibyl-db-backup.lock"
STAMP="$(date -u +%Y-%m-%d)"
TAG="backup-${STAMP}"
WORK_DIR="$(mktemp -d /tmp/sibyl-db-backup.XXXXXX)"
trap 'rm -rf "$WORK_DIR"' EXIT

# Growth guardrail: past this, we near the 2 GiB release-asset cap — split
# or move re-ingestable tables out before it bites (panel).
MAX_DUMP_BYTES=$((1536 * 1024 * 1024)) # 1.5 GiB

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[db-backup] another run holds $LOCK_FILE — exiting" >&2
    exit 0
fi

# Load DB creds + recipient from the repo .env when not already in the env
# (the systemd unit uses EnvironmentFile=/etc/sibyl/env instead).
if [[ -f "$REPO_DIR/.env" ]]; then
    while IFS='=' read -r k v; do
        [[ "$k" =~ ^(DB_HOST|DB_PORT|DB_USER|DB_PASSWORD|DB_NAME|AGE_BACKUP_RECIPIENT)$ ]] || continue
        [[ -n "${!k:-}" ]] || export "$k=$v"
    done < <(grep -E "^(DB_|AGE_BACKUP_RECIPIENT)" "$REPO_DIR/.env")
fi

: "${AGE_BACKUP_RECIPIENT:?AGE_BACKUP_RECIPIENT (age public key) is required}"
: "${DB_NAME:?DB_NAME is required}"
export PGPASSWORD="${DB_PASSWORD:?DB_PASSWORD is required}"
DB_HOST="${DB_HOST:-127.0.0.1}"
DB_PORT="${DB_PORT:-5432}"
DB_USER="${DB_USER:-sibyl}"

command -v age >/dev/null || { echo "[db-backup] age not installed" >&2; exit 1; }
gh auth status >/dev/null 2>&1 || { echo "[db-backup] gh not authenticated" >&2; exit 1; }

# Idempotent per day — but a release is only COMPLETE with all 3 assets
# (panel: gh uploads sequentially, so a killed run leaves a partial release
# that a naive existence check would treat as done, silently losing the
# week). Partial/draft leftovers are deleted and rebuilt.
if gh release view "$TAG" --repo "$BACKUP_REPO" >/dev/null 2>&1; then
    ASSET_COUNT=$(gh release view "$TAG" --repo "$BACKUP_REPO" --json assets --jq '.assets | length')
    IS_DRAFT=$(gh release view "$TAG" --repo "$BACKUP_REPO" --json isDraft --jq '.isDraft')
    if [[ "$ASSET_COUNT" -eq 3 && "$IS_DRAFT" == "false" ]]; then
        echo "[db-backup] $TAG complete (3 assets, published) — no-op"
        exit 0
    fi
    echo "[db-backup] $TAG exists but is partial (assets=$ASSET_COUNT draft=$IS_DRAFT) — rebuilding" >&2
    gh release delete "$TAG" --repo "$BACKUP_REPO" --yes --cleanup-tag
fi

echo "[db-backup] dumping $DB_NAME → $WORK_DIR"
DUMP="$WORK_DIR/sibyl_${STAMP}.dump"
ROLES="$WORK_DIR/roles_${STAMP}.sql"
pg_dump -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" \
    -Fc --no-owner --no-acl -f "$DUMP"
# Roles are NOT in pg_dump; a fresh box needs them (tiny file).
pg_dumpall -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" --roles-only > "$ROLES"

DUMP_BYTES=$(stat -c%s "$DUMP" 2>/dev/null || stat -f%z "$DUMP")
if (( DUMP_BYTES > MAX_DUMP_BYTES )); then
    echo "[db-backup] WARNING: dump is $((DUMP_BYTES / 1024 / 1024)) MiB — nearing the 2 GiB asset cap" >&2
fi

echo "[db-backup] encrypting (recipient-only — this host cannot decrypt)"
age -r "$AGE_BACKUP_RECIPIENT" -o "$DUMP.age" "$DUMP"
age -r "$AGE_BACKUP_RECIPIENT" -o "$ROLES.age" "$ROLES"
rm -f "$DUMP" "$ROLES" # never upload or leave plaintext

(cd "$WORK_DIR" && sha256sum ./*.age > "manifest_${STAMP}.sha256")

# Draft-then-publish: the release only becomes visible/complete once all
# three assets uploaded (panel — approximates atomicity; a mid-upload death
# leaves a DRAFT the next run's partial-check deletes and rebuilds).
echo "[db-backup] creating draft release $TAG on $BACKUP_REPO"
gh release create "$TAG" --repo "$BACKUP_REPO" --draft \
    --title "sibyl DB backup ${STAMP}" \
    --notes "Encrypted weekly pg_dump (-Fc, TimescaleDB-complete). Restore: scripts/restore_db_from_github.sh in sibyl-o/sibyl. Dump: $((DUMP_BYTES / 1024 / 1024)) MiB plaintext." \
    "$WORK_DIR/sibyl_${STAMP}.dump.age" \
    "$WORK_DIR/roles_${STAMP}.sql.age" \
    "$WORK_DIR/manifest_${STAMP}.sha256"
gh release edit "$TAG" --repo "$BACKUP_REPO" --draft=false
echo "[db-backup] $TAG published"

echo "[db-backup] pruning old releases (28d + 6 monthly keepers)"
RELEASES_JSON=$(gh release list --repo "$BACKUP_REPO" --limit 200 --json tagName,createdAt)
TOTAL_BACKUPS=$(echo "$RELEASES_JSON" | python3 -c "import json,sys; print(sum(1 for r in json.load(sys.stdin) if r['tagName'].startswith('backup-')))")
DELETIONS=$(echo "$RELEASES_JSON" | python3 "$REPO_DIR/scripts/backup_retention.py")
N_DELETE=$(echo "$DELETIONS" | grep -c . || true)
# Defense-in-depth vs a selector bug: never delete everything.
if (( N_DELETE >= TOTAL_BACKUPS )); then
    echo "[db-backup] REFUSING prune: selector wants $N_DELETE of $TOTAL_BACKUPS backups — selector bug?" >&2
    exit 1
fi
for tag in $DELETIONS; do
    [[ "$tag" == backup-* ]] || continue # shell-side guard mirrors the selector's
    echo "[db-backup] deleting $tag"
    gh release delete "$tag" --repo "$BACKUP_REPO" --yes --cleanup-tag
done

echo "[db-backup] OK — $TAG uploaded, $(echo "$DELETIONS" | grep -c . || true) pruned"

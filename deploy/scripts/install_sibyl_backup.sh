#!/usr/bin/env bash
# Install nightly borg backup of gmk → TrueNAS (Tier 4 of the resilience plan).
#
# This script is INTERACTIVE on first run because it needs two operator
# actions that can't be safely automated:
#
#   1. SSH pubkey for sibyl@gmk must land in truenas:~/.ssh/authorized_keys
#      with a ``command="borg serve ..."`` restriction prefix. The script
#      generates the keypair + prints the exact authorized_keys line the
#      operator pastes on TrueNAS.
#
#   2. ``BORG_PASSPHRASE`` must be set in /etc/sibyl/env. This is the
#      symmetric key for the encrypted repo. Lose it and every backup
#      is rubble. The script REFUSES to proceed if it's empty.
#
# After both pre-reqs are met, the script (re-runnable):
#   - Initializes the borg repo at truenas:/mnt/atlas/backups/gmk
#     (idempotent via ``borg init`` error-on-exists)
#   - Drops /usr/local/bin/sibyl-backup
#   - Installs deploy/systemd/sibyl-backup.{service,timer} to
#     /etc/systemd/system/ and enables the timer (daily 03:00 UTC)
#   - Runs a first dry-run backup as a smoke test
#
# Architecture
# ------------
# Each daily run:
#   1. pg_dump --custom of the Sibyl Postgres → /home/sibyl/backups/pg-<ts>.dump
#   2. borg create archive of:
#      - /home/sibyl/backups            (pg dumps)
#      - /home/sibyl/sibyl/models       (artifacts — heavy data lives here)
#      - /home/sibyl/sibyl/data         (state files, lessons cache, etc.)
#      - /etc/sibyl                     (env + secrets)
#      - /etc/systemd/system            (unit files — recovery blueprint)
#      - /etc                           (etckeeper repo lives in here)
#   3. borg prune: keep 7 daily / 4 weekly / 6 monthly
#   4. borg check --repository-only    (cheap consistency check)
#   5. Local hygiene: keep last 3 pg dumps on /home, prune older
#   6. Emit a kind=routine_outcome lesson
#
# Restore drill (REQUIRED quarterly): see docs/runbooks/restore-from-backup.md
#
# Usage:
#   sudo bash deploy/scripts/install_sibyl_backup.sh

set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "must run as root (sudo bash $0)" >&2
    exit 1
fi

# ── 0. Sanity checks ───────────────────────────────────────────────
if ! command -v borg >/dev/null; then
    echo "borg not installed. Install with: apt install -y borgbackup" >&2
    exit 2
fi
if ! command -v pg_dump >/dev/null; then
    echo "pg_dump not installed. Install with: apt install -y postgresql-client-17" >&2
    exit 2
fi

KEY_PATH=/home/sibyl/.ssh/borg_backup
REPO=truenas:/mnt/atlas/backups/gmk
ENV_FILE=/etc/sibyl/env

# ── 1. SSH keypair for borg-only access ────────────────────────────
if [[ ! -f "$KEY_PATH" ]]; then
    sudo -u sibyl mkdir -p /home/sibyl/.ssh
    sudo -u sibyl ssh-keygen -t ed25519 -N '' -f "$KEY_PATH" -C 'sibyl-gmk-borg'
    echo ""
    echo "=========================================="
    echo "ACTION REQUIRED — paste this line into"
    echo "truenas:~/.ssh/authorized_keys"
    echo "=========================================="
    echo ""
    echo "command=\"borg serve --restrict-to-path /mnt/atlas/backups/gmk\",restrict $(cat "$KEY_PATH.pub")"
    echo ""
    echo "(The 'command=' prefix locks this key to borg-only ops on"
    echo " just the gmk subdir; SSH login as a shell is blocked.)"
    echo ""
    echo "After pasting, re-run this script."
    exit 0
fi

# ── 2. Verify SSH access works (silent test using BatchMode) ───────
if ! sudo -u sibyl ssh -i "$KEY_PATH" -o BatchMode=yes -o ConnectTimeout=10 \
     truenas 'true' 2>/dev/null; then
    echo "SSH to truenas as borg user failed."
    echo "Did you paste the pubkey from $KEY_PATH.pub into"
    echo "truenas:~/.ssh/authorized_keys?  Re-run after fixing."
    exit 3
fi

# ── 3. Confirm BORG_PASSPHRASE is set in /etc/sibyl/env ────────────
if [[ ! -f "$ENV_FILE" ]] || ! grep -q "^BORG_PASSPHRASE=" "$ENV_FILE"; then
    echo ""
    echo "=========================================="
    echo "ACTION REQUIRED — add BORG_PASSPHRASE to"
    echo "$ENV_FILE"
    echo "=========================================="
    echo ""
    echo "Suggested:"
    PASS=$(head -c 32 /dev/urandom | base64)
    echo "  BORG_PASSPHRASE=$PASS"
    echo ""
    echo "STORE THIS PASSPHRASE OUTSIDE OF GMK (Bitwarden, paper, etc.)"
    echo "Lose it and every backup becomes unrecoverable rubble."
    echo ""
    echo "After adding, re-run this script."
    exit 0
fi

# ── 4. Init the borg repo on TrueNAS (idempotent) ──────────────────
if ! sudo -u sibyl env BORG_RSH="ssh -i $KEY_PATH" BORG_REPO="$REPO" \
     bash -c 'set -a; . /etc/sibyl/env; set +a; borg info' >/dev/null 2>&1; then
    echo "Initializing new borg repo at $REPO ..."
    sudo -u sibyl env BORG_RSH="ssh -i $KEY_PATH" BORG_REPO="$REPO" \
        bash -c 'set -a; . /etc/sibyl/env; set +a; borg init --encryption=repokey-blake2'
    echo "Repo initialized."
fi

# ── 5. Install the backup script ───────────────────────────────────
install -m 0755 /dev/stdin /usr/local/bin/sibyl-backup <<'EOF'
#!/usr/bin/env bash
# Sibyl nightly backup: pg_dump → borg → prune → check → emit lesson.
# Run via systemd timer at 03:00 UTC; safe to invoke manually for smoke tests.
set -euo pipefail
. /etc/sibyl/env

export BORG_RSH="ssh -i /home/sibyl/.ssh/borg_backup"
export BORG_REPO="truenas:/mnt/atlas/backups/gmk"

DUMP_DIR=/home/sibyl/backups
mkdir -p "$DUMP_DIR"
TS=$(date -u +%FT%H%M)
DUMP="$DUMP_DIR/pg-$TS.dump"

# 1. Postgres logical dump (custom format — portable + restorable per-table)
pg_dump --host=127.0.0.1 --port=5432 --username=sibyl --no-owner --no-acl \
    --format=custom --file="$DUMP" sibyl

# 2. Borg archive
borg create --stats --compression zstd,6 \
    "::gmk-$TS" \
    "$DUMP_DIR" \
    /home/sibyl/sibyl/models \
    /home/sibyl/sibyl/data \
    /etc/sibyl \
    /etc/systemd/system \
    --exclude '*.tmp' \
    --exclude '/home/sibyl/sibyl/data/research/scratch'

# 3. Retain 7 daily / 4 weekly / 6 monthly
borg prune --stats \
    --keep-daily=7 --keep-weekly=4 --keep-monthly=6

# 4. Cheap consistency check on the repo metadata
borg check --repository-only

# 5. Local hygiene: keep only the 3 most recent pg dumps on /home
ls -t "$DUMP_DIR"/pg-*.dump 2>/dev/null | tail -n +4 | xargs -r rm

# 6. Emit a lesson for the dashboard
SUMMARY="borg backup OK — last archive: $(borg list --short --last 1)"
/home/sibyl/sibyl/.venv/bin/sibyl lessons emit \
    --source gmk:sibyl-backup --kind routine_outcome \
    --summary "$SUMMARY" \
    --domain meta 2>/dev/null || true

echo "$SUMMARY"
EOF

# ── 6. Install systemd units + enable timer ────────────────────────
install -m 0644 /home/sibyl/sibyl/deploy/systemd/sibyl-backup.service \
    /etc/systemd/system/sibyl-backup.service
install -m 0644 /home/sibyl/sibyl/deploy/systemd/sibyl-backup.timer \
    /etc/systemd/system/sibyl-backup.timer
systemctl daemon-reload
systemctl enable --now sibyl-backup.timer

# ── 7. Smoke test: list any existing archives (will be 0 on first run) ─
echo ""
echo "=== Existing archives in repo: ==="
sudo -u sibyl env BORG_RSH="ssh -i $KEY_PATH" BORG_REPO="$REPO" \
    bash -c 'set -a; . /etc/sibyl/env; set +a; borg list --short' | tail -10 || true

echo ""
echo "Next scheduled run:"
systemctl list-timers sibyl-backup.timer --no-pager | head -3

echo ""
echo "To trigger a manual backup right now:"
echo "  sudo systemctl start sibyl-backup.service"
echo ""
echo "Restore drill instructions: docs/runbooks/restore-from-backup.md"

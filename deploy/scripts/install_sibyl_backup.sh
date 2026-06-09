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
#      - /etc/sibyl                     (secrets via env.backup-only; the
#                                        runtime env is excluded — P1-5
#                                        split, see install_env_split.sh)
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

# Clean up the legacy local borg repo at /home/sibyl/backups/borg-repo/
# (pre-BorgWarehouse). Without removal, borg create traverses it
# during the /home/sibyl/backups source and emits permission-denied
# warnings (the repo's chunks dir is 0700 sibyl-owned and root can
# read it, but the warning emits anyway from a different code path).
# The legacy repo is unused — BorgWarehouse is the only target now.
if [[ -d /home/sibyl/backups/borg-repo ]]; then
    echo "removing legacy local borg repo at /home/sibyl/backups/borg-repo/"
    rm -rf /home/sibyl/backups/borg-repo
fi

KEY_PATH=/home/sibyl/.ssh/borg_backup
# BorgWarehouse app on TrueNAS exposes its own SSH endpoint on a
# non-standard port (default 30407). Repo URL format:
#   ssh://borgwarehouse@<truenas-host>:<port>/./<repo-id>
# Where <repo-id> is the per-repo random string BorgWarehouse generates
# via its WebUI. The corresponding pubkey is added to the repo in the
# WebUI (BorgWarehouse manages its own authorized_keys per repo).
#
# Override these via /etc/sibyl/env if the BorgWarehouse port or repo
# ID ever changes:
#   BORG_REPO_URL=ssh://borgwarehouse@truenas-scale/./<new-id>
#   BORG_SSH_PORT=30407
BORG_SSH_PORT_DEFAULT=30407
BORG_REPO_DEFAULT="ssh://borgwarehouse@truenas-scale/./c3d6d02a"
ENV_FILE=/etc/sibyl/env

# ── 1. SSH keypair for borg-only access ────────────────────────────
if [[ ! -f "$KEY_PATH" ]]; then
    sudo -u sibyl mkdir -p /home/sibyl/.ssh
    sudo -u sibyl ssh-keygen -t ed25519 -N '' -f "$KEY_PATH" -C 'sibyl-gmk-borg'
    echo ""
    echo "=========================================="
    echo "ACTION REQUIRED — paste this pubkey into"
    echo "the BorgWarehouse WebUI for the gmk repo:"
    echo "=========================================="
    echo ""
    cat "$KEY_PATH.pub"
    echo ""
    echo "BorgWarehouse manages its own authorized_keys per-repo."
    echo "WebUI default: http://truenas-scale:30406"
    echo ""
    echo "After pasting + creating the repo, re-run this script."
    exit 0
fi

# Source env so BORG_REPO_URL / BORG_SSH_PORT overrides are honored.
# shellcheck disable=SC1090
[[ -f "$ENV_FILE" ]] && source "$ENV_FILE"
BORG_SSH_PORT="${BORG_SSH_PORT:-$BORG_SSH_PORT_DEFAULT}"
REPO="${BORG_REPO_URL:-$BORG_REPO_DEFAULT}"

# ── 2. Verify SSH access works ──────────────────────────────────────
# BorgWarehouse's authorized_keys uses a forced command (``borg serve``)
# so the SSH session immediately exits with borg's argparse error if
# we try to send 'true' as the command. Acceptable proof-of-life:
# borg-related stderr in the first 200 chars. Anything else = real
# connection failure.
SSH_PROBE=$(sudo -u sibyl ssh -i "$KEY_PATH" -p "$BORG_SSH_PORT" \
    -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new \
    borgwarehouse@truenas-scale 'true' 2>&1 | head -c 200 || true)
if ! echo "$SSH_PROBE" | grep -qE "borg|init|create"; then
    echo "SSH to BorgWarehouse on truenas-scale:$BORG_SSH_PORT failed."
    echo "Probe response: $SSH_PROBE"
    echo ""
    echo "Did you paste $KEY_PATH.pub into the BorgWarehouse repo?"
    echo "WebUI: http://truenas-scale:30406"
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

# ── 4. Init the borg repo (idempotent) ──────────────────────────────
# Sibyl-user HOME must be passed explicitly — without it the sudo -u
# inherits HOME=/root from the calling shell, and borg fails with
# "Permission denied: '/root/.config'" trying to write its cache there.
if ! sudo -u sibyl env \
        HOME=/home/sibyl \
        BORG_RSH="ssh -i $KEY_PATH -p $BORG_SSH_PORT" \
        BORG_REPO="$REPO" \
        BORG_PASSPHRASE="$BORG_PASSPHRASE" \
        borg info >/dev/null 2>&1; then
    echo "Initializing new borg repo at $REPO ..."
    sudo -u sibyl env \
        HOME=/home/sibyl \
        BORG_RSH="ssh -i $KEY_PATH -p $BORG_SSH_PORT" \
        BORG_REPO="$REPO" \
        BORG_PASSPHRASE="$BORG_PASSPHRASE" \
        borg init --encryption=repokey-blake2
    echo "Repo initialized."
fi

# ── 5. Install the backup script ───────────────────────────────────
install -m 0755 /dev/stdin /usr/local/bin/sibyl-backup <<'EOF'
#!/usr/bin/env bash
# Sibyl nightly backup: pg_dump → borg → prune → check → emit lesson.
#
# Intended invocation: ``sudo systemctl start sibyl-backup.service``,
# which loads /etc/sibyl/env via the unit's EnvironmentFile= directive.
# The runtime /etc/sibyl/env is 0640 root:sibyl (postmortem 2026-05-13
# P0-1); direct ``./sibyl-backup`` from a non-sibyl user would hit
# "Permission denied" on the env source. We don't source it here —
# systemd already injected it.
set -euo pipefail

# BorgWarehouse endpoint. systemd's EnvironmentFile injection provides
# BORG_PASSPHRASE + any operator overrides for BORG_REPO_URL and
# BORG_SSH_PORT. Defaults below cover the current BorgWarehouse install.
#
# UserKnownHostsFile pins the known_hosts location to sibyl's, where
# the host key fingerprint was first accepted. Without this, ssh
# (running as the root user under systemd) looks at /root/.ssh/
# known_hosts (empty) and refuses with "Host key verification failed".
# accept-new lets the first run also work cleanly on a fresh host;
# strict afterwards.
export BORG_RSH="ssh -i /home/sibyl/.ssh/borg_backup -p ${BORG_SSH_PORT:-30407} -o UserKnownHostsFile=/home/sibyl/.ssh/known_hosts -o StrictHostKeyChecking=accept-new"
export BORG_REPO="${BORG_REPO_URL:-ssh://borgwarehouse@truenas-scale/./c3d6d02a}"
export HOME=/home/sibyl

DUMP_DIR=/home/sibyl/backups
mkdir -p "$DUMP_DIR"
TS=$(date -u +%FT%H%M)
DUMP="$DUMP_DIR/pg-$TS.dump"

# 1. Postgres logical dump (custom format — portable + restorable per-table).
# /etc/sibyl/env supplies DB_PASSWORD; pg_dump reads PGPASSWORD (or
# ~/.pgpass). Map between the two with a one-liner; alternative would
# be writing a .pgpass file but the env-var mapping is simpler and
# means there's no extra file to rotate when the password changes.
# Hostname/port/user default to localhost:5432/sibyl matching the
# Docker-compose Postgres on gmk, but accept env overrides for
# portability to other hosts.
export PGPASSWORD="${PGPASSWORD:-${DB_PASSWORD:-}}"
pg_dump \
    --host="${DB_HOST:-127.0.0.1}" --port="${DB_PORT:-5432}" \
    --username="${DB_USER:-sibyl}" \
    --no-owner --no-acl \
    --format=custom --file="$DUMP" "${DB_NAME:-sibyl}"

# 2. Borg archive.
#
# Env split (postmortem 2026-05-13 P1-5): the archive carries
# /etc/sibyl/env.backup-only (0600 root:root), NEVER the runtime
# /etc/sibyl/env (0640 root:sibyl, loaded by 100+ units — archiving
# it is what motivated the perms change that caused the outage).
# Refresh the backup copy here, sync-on-backup, so it can never go
# stale and no operator dual-write discipline is needed. We run as
# root (unit User=root), so the install is free.
if [ -f /etc/sibyl/env ]; then
    install -m 0600 -o root -g root /etc/sibyl/env /etc/sibyl/env.backup-only
fi
borg create --stats --compression zstd,6 \
    "::gmk-$TS" \
    "$DUMP_DIR" \
    /home/sibyl/sibyl/models \
    /home/sibyl/sibyl/data \
    /etc/sibyl \
    /etc/systemd/system \
    --exclude '*.tmp' \
    --exclude '/etc/sibyl/env' \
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
sudo -u sibyl env \
    HOME=/home/sibyl \
    BORG_RSH="ssh -i $KEY_PATH -p $BORG_SSH_PORT" \
    BORG_REPO="$REPO" \
    BORG_PASSPHRASE="$BORG_PASSPHRASE" \
    borg list --short 2>&1 | tail -10 || true

echo ""
echo "Next scheduled run:"
systemctl list-timers sibyl-backup.timer --no-pager | head -3

echo ""
echo "To trigger a manual backup right now:"
echo "  sudo systemctl start sibyl-backup.service"
echo ""
echo "Restore drill instructions: docs/runbooks/restore-from-backup.md"

#!/usr/bin/env bash
# Phase 4 installer — mount external USB drive, init second borg repo,
# enable backup + restore-drill timers. Idempotent.
#
# Pre-requisites:
#   - External USB drive plugged into gmk (run `lsblk -o NAME,SIZE,FSTYPE,MOUNTPOINT`
#     to identify; this script asks for the device path).
#   - /etc/sibyl/borg.env present with BORG_PASSPHRASE (same secret as the
#     TrueNAS layer — single passphrase recovers either repo).
#   - Repo files already on disk (this script reads `deploy/systemd/sibyl-borg-*-external.*`).
#
# What it does (in order, each step skipped if already done):
#   1. Confirm /etc/sibyl/borg.env + BORG_PASSPHRASE present.
#   2. Ask for the USB device (e.g. /dev/sda1). Format ext4 ONLY if confirmed.
#   3. Add /etc/fstab entry with nofail+x-systemd.automount (boot-safe).
#   4. Mount /mnt/sibyl-external, set sibyl ownership.
#   5. `borg init` the second repo (skip if already initialized).
#   6. Sync new systemd units via scripts/sync_system_units.sh.
#   7. Enable both new timers (backup + drill).
#   8. Manual first-fire of backup + drill to prove the pipeline.
#
# Run on gmk as the sibyl user:
#   cd /home/sibyl/sibyl && bash scripts/setup_external_backup.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
MOUNT_POINT="/mnt/sibyl-external"
REPO_PATH="${MOUNT_POINT}/borg-repo"
FSTAB_TAG="# sibyl-external-backup"

log() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*"; }
abort() { log "ABORT: $*"; exit 1; }

# ── 1. Sanity ─────────────────────────────────────────────────────────
if [ "$(whoami)" = "root" ]; then
    abort "run as sibyl, not root (script uses sudo where needed)"
fi
if [ ! -r /etc/sibyl/borg.env ]; then
    abort "/etc/sibyl/borg.env unreadable — check perms (should be 0640 root:sibyl)"
fi
sudo grep -q "^BORG_PASSPHRASE=" /etc/sibyl/borg.env \
    || abort "BORG_PASSPHRASE missing from /etc/sibyl/borg.env — set it first (must match TrueNAS)"

# ── 2. Identify + (optionally) format the USB device ─────────────────
if mountpoint -q "$MOUNT_POINT" 2>/dev/null; then
    log "step 2: already mounted at $MOUNT_POINT — skipping format/mount setup"
    DEV_PATH=""
else
    log "step 2: identifying USB device"
    lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINT,UUID,MODEL
    echo
    read -r -p "Device path for the 1 TB external (e.g. /dev/sda1): " DEV_PATH
    [ -b "$DEV_PATH" ] || abort "$DEV_PATH is not a block device"

    CURRENT_FS=$(lsblk -no FSTYPE "$DEV_PATH" 2>/dev/null || echo "")
    if [ "$CURRENT_FS" != "ext4" ]; then
        log "current fs: '$CURRENT_FS' (not ext4)"
        read -r -p "Reformat $DEV_PATH as ext4 (label=sibyl-backups)? Type 'yes' to confirm: " ANS
        if [ "$ANS" = "yes" ]; then
            sudo mkfs.ext4 -L sibyl-backups "$DEV_PATH"
        else
            abort "operator declined reformat — re-run with ext4 to proceed"
        fi
    else
        log "current fs is ext4 — proceeding without reformat"
    fi
fi

# ── 3. /etc/fstab entry ───────────────────────────────────────────────
log "step 3: ensure /etc/fstab entry exists"
if ! sudo grep -qF "$FSTAB_TAG" /etc/fstab; then
    # Get UUID for fstab — prefer current mount source, else the DEV_PATH chosen above.
    if mountpoint -q "$MOUNT_POINT"; then
        UUID=$(findmnt -no UUID "$MOUNT_POINT")
    else
        UUID=$(sudo blkid -s UUID -o value "$DEV_PATH")
    fi
    [ -n "$UUID" ] || abort "could not determine UUID for $DEV_PATH"
    log "adding fstab entry (UUID=$UUID)"
    echo "UUID=$UUID  $MOUNT_POINT  ext4  defaults,nofail,x-systemd.automount,x-systemd.device-timeout=10  0  2  $FSTAB_TAG" \
        | sudo tee -a /etc/fstab > /dev/null
    sudo systemctl daemon-reload
else
    log "fstab entry already present — skipping"
fi

# ── 4. Mount + ownership ──────────────────────────────────────────────
log "step 4: mount + ownership"
sudo mkdir -p "$MOUNT_POINT"
if ! mountpoint -q "$MOUNT_POINT"; then
    sudo systemctl restart "$(systemd-escape -p --suffix=automount "$MOUNT_POINT")" 2>/dev/null || true
    sudo mount "$MOUNT_POINT" || abort "mount $MOUNT_POINT failed"
fi
sudo chown -R sibyl:sibyl "$MOUNT_POINT"
log "mounted: $(findmnt -no SOURCE,TARGET,FSTYPE,OPTIONS "$MOUNT_POINT")"

# ── 5. borg init (idempotent) ─────────────────────────────────────────
log "step 5: borg init (skip if exists)"
# Source the env so BORG_PASSPHRASE is in scope.
set -a; sudo -E bash -c 'cat /etc/sibyl/borg.env' > /tmp/borg.env.$$
. /tmp/borg.env.$$
rm -f /tmp/borg.env.$$
set +a

if BORG_REPO="$REPO_PATH" borg info >/dev/null 2>&1; then
    log "repo already initialized at $REPO_PATH"
else
    log "initializing repokey-blake2 repo at $REPO_PATH"
    mkdir -p "$REPO_PATH"
    BORG_REPO="$REPO_PATH" borg init --encryption=repokey-blake2
fi

# ── 6. Sync the new system units ──────────────────────────────────────
log "step 6: sync new systemd units"
if [ -x "$REPO_ROOT/scripts/sync_system_units.sh" ]; then
    sudo bash "$REPO_ROOT/scripts/sync_system_units.sh"
else
    abort "scripts/sync_system_units.sh missing — fix the repo or copy units manually"
fi

# ── 7. Enable the timers ──────────────────────────────────────────────
log "step 7: enable new timers"
sudo systemctl enable --now sibyl-borg-backup-external.timer
sudo systemctl enable sibyl-borg-restore-drill-external.timer
# Drill timer is calendar-only; don't --now it (would trigger out of cadence).

# ── 8. Smoke test ─────────────────────────────────────────────────────
log "step 8: smoke test — manual backup fire"
read -r -p "Trigger an immediate backup to the external repo right now? [y/N] " ANS
if [ "$ANS" = "y" ] || [ "$ANS" = "Y" ]; then
    sudo systemctl start sibyl-borg-backup-external.service
    sleep 5
    sudo journalctl -u sibyl-borg-backup-external.service --since '-2 min' --no-pager | tail -30
fi

log "done. Verify:"
echo "  systemctl list-timers | grep -E 'sibyl-borg-backup(-external)?\.timer'"
echo "  BORG_REPO=$REPO_PATH borg list | tail -5"
echo "  systemctl --user list-timers | grep restore-drill   # (TrueNAS drill is user-scope only for legacy reasons; both are now system-scope per the plan)"
echo "  systemctl list-timers | grep restore-drill"

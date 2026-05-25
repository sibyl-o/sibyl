#!/usr/bin/env bash
# Install tmpfs /tmp in /etc/fstab on gmk. Idempotent — re-running is
# a no-op if the line is already present.
#
# Replaces the Debian installer's default 2.7 GB ext4 /tmp partition
# (/dev/nvme0n1p5) with tmpfs (RAM-backed, 16 GB cap, demand-allocated).
# See deploy/etc/fstab.snippet.gmk for the full rationale.
#
# WHAT THIS SCRIPT DOES:
#   1. Snapshot /etc/fstab to a timestamped .bak file.
#   2. Detect any existing /tmp mount line. If it's already tmpfs with
#      the same size, exit clean. If it's a different partition (the
#      stock Debian ext4), comment it out — don't delete, leaves a
#      paper trail for the operator.
#   3. Insert the tmpfs line.
#   4. systemctl daemon-reload so the new mount unit gets generated.
#   5. WARN that a reboot is required for the swap to take effect —
#      cannot live-unmount /tmp because the GUI session has open
#      file handles there.
#
# Run on gmk as root (sudo bash scripts/install_tmpfs_tmp.sh).

set -euo pipefail

FSTAB=/etc/fstab
TMPFS_LINE="tmpfs           /tmp            tmpfs   defaults,nodev,nosuid,size=16G 0 0"
SIBYL_TAG="# sibyl-tmpfs"

log() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*"; }
abort() { log "ABORT: $*"; exit 1; }

if [[ $EUID -ne 0 ]]; then
    abort "must run as root (sudo bash $0)"
fi

# ── 1. Snapshot fstab ──────────────────────────────────────────────
BACKUP="${FSTAB}.bak.$(date -u +%Y%m%d-%H%M%S)"
cp "$FSTAB" "$BACKUP"
log "snapshot: $BACKUP"

# ── 2. Existing /tmp mount detection ───────────────────────────────
# Match any non-comment line where /tmp is the second whitespace-
# separated field. Skip lines we already inserted (the SIBYL_TAG).
EXISTING=$(awk -v tag="$SIBYL_TAG" '
    /^[[:space:]]*#/ { next }
    $2 == "/tmp" && index($0, tag) == 0 { print NR ":" $0 }
' "$FSTAB")

if [[ -n "$EXISTING" ]]; then
    log "found existing /tmp mount(s):"
    echo "$EXISTING" | sed 's/^/    /' >&2
    # Comment them out — operator can re-enable by deleting the
    # leading "#sibyl-disabled# " prefix if they ever revert.
    sed -i -E 's|^([^#].* /tmp .*)|#sibyl-disabled# \1|' "$FSTAB"
    log "commented out pre-existing /tmp mount(s)"
fi

# ── 3. Insert the tmpfs line (idempotent) ──────────────────────────
if grep -qF "$SIBYL_TAG" "$FSTAB"; then
    log "tmpfs /tmp already installed by this script (tag found) — skipping insert"
else
    {
        echo ""
        echo "$SIBYL_TAG  installed by scripts/install_tmpfs_tmp.sh on $(date -u +%Y-%m-%d)"
        echo "$TMPFS_LINE"
    } >> "$FSTAB"
    log "appended tmpfs /tmp to $FSTAB"
fi

# ── 4. Validate parse + reload ─────────────────────────────────────
if ! findmnt --verify --tab-file "$FSTAB" 2>&1 | grep -qE "^0 parse errors"; then
    log "WARN: findmnt --verify reports parse issues — review $FSTAB"
    findmnt --verify --tab-file "$FSTAB" 2>&1 | tail -10 >&2
fi
systemctl daemon-reload
log "daemon-reload done"

# ── 5. Reboot reminder ─────────────────────────────────────────────
log ""
if findmnt -no FSTYPE /tmp | grep -qE '^tmpfs$'; then
    log "Current /tmp is ALREADY tmpfs — no reboot needed."
else
    log "Current /tmp is $(findmnt -no FSTYPE /tmp) — REBOOT required to switch to tmpfs."
    log "  Schedule via: sudo systemd-run --on-active=20min --unit=sibyl-tmpfs-switch.service shutdown -r now 'tmpfs /tmp switchover'"
    log "  Or just: sudo reboot (at a maintenance window)"
fi
log ""
log "After reboot:"
log "  df -h /tmp     # should show: tmpfs 16G"
log "  Memory feedback_tmpfs_ipc_fragility.md: producer services auto-fire on boot"
log "  to repopulate /tmp/sibyl-dx after the wipe (sync_user_units.sh"
log "  auto-enabled them as of PR #410 / Tier C)."

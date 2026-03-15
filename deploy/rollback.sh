#!/usr/bin/env bash
# Manual rollback: list releases, pick previous, swap symlink, restart.
# Usage: ./rollback.sh [release-dir-name]
set -euo pipefail

DEPLOY_ROOT="/opt/sibyl"
RELEASES_DIR="$DEPLOY_ROOT/releases"
CURRENT_LINK="$DEPLOY_ROOT/current"
DEPLOY_LOG="$DEPLOY_ROOT/deploy.log"

log() { echo "[rollback] $(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$DEPLOY_LOG"; }

CURRENT=$(readlink -f "$CURRENT_LINK" 2>/dev/null || echo "none")
echo "Current release: $(basename "$CURRENT")"
echo ""
echo "Available releases:"
# shellcheck disable=SC2012
ls -1dt "$RELEASES_DIR"/*/ | while read -r dir; do
    name=$(basename "$dir")
    if [ "$dir" = "$CURRENT/" ] || [ "${dir%/}" = "$CURRENT" ]; then
        echo "  $name  <- CURRENT"
    else
        echo "  $name"
    fi
done
echo ""

if [ $# -ge 1 ]; then
    TARGET="$RELEASES_DIR/$1"
else
    # Pick the most recent release that isn't current
    # shellcheck disable=SC2012
    TARGET=$(ls -1dt "$RELEASES_DIR"/*/ | grep -v "$(basename "$CURRENT")" | head -1)
    TARGET="${TARGET%/}"
fi

if [ ! -d "$TARGET" ]; then
    echo "ERROR: Release directory not found: $TARGET"
    exit 1
fi

TARGET_NAME=$(basename "$TARGET")
echo "Rolling back to: $TARGET_NAME"
read -rp "Continue? [y/N] " confirm
if [ "$confirm" != "y" ] && [ "$confirm" != "Y" ]; then
    echo "Aborted."
    exit 0
fi

ln -sfn "$TARGET" "$CURRENT_LINK.new"
mv -T "$CURRENT_LINK.new" "$CURRENT_LINK"
log "Rolled back: current -> $TARGET_NAME"

echo "Restarting sibyl-trader..."
sudo systemctl restart sibyl-trader.service

echo "Waiting for service to become active (up to 30s)..."
TRIES=0
MAX_TRIES=15
while [ "$TRIES" -lt "$MAX_TRIES" ]; do
    sleep 2
    if systemctl is-active --quiet sibyl-trader.service; then
        log "Rollback to $TARGET_NAME successful — service active (after $((TRIES * 2 + 2))s)"
        echo "Rollback successful. Service is active."
        exit 0
    fi
    TRIES=$((TRIES + 1))
done
log "WARNING: Rollback to $TARGET_NAME — service NOT active after 30s"
echo "WARNING: Service is not active after rollback!"
echo "Check: journalctl -u sibyl-trader -n 30"

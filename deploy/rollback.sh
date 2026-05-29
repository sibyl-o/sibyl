#!/usr/bin/env bash
# ⚠️  DEPRECATED for the live host (DEP-1, audit 2026-05-29): this script
# swaps the /opt/sibyl/current symlink + restarts sibyl-trader.service, but
# production runs from /home/sibyl/sibyl (git pull) and no unit reads
# /opt/sibyl/current. To roll back the LIVE host, use a git-revision
# rollback — see docs/runbooks/rollback.md. Kept for the /opt pipeline.
#
# Manual rollback: list releases, pick previous, swap symlink, restart.
#
# Usage:
#   ./rollback.sh [release-dir-name]
#   ./rollback.sh --full [release-dir-name]
#   ./rollback.sh -y [release-dir-name]      # DEP-7: non-interactive
#
# Modes:
#   default  — restarts sibyl-trader.service only (the system-scope
#              binary path). Fast, low-blast-radius.
#   --full   — also restarts all paper-trader / DX / Festina / copy-trader
#              user-scope units that share the same code path. Use when
#              a code rollback affects more than the main trader (e.g.
#              shared library change, schema-aware feature regression).
#              Per Tier-2 audit (DevOps #5, 2026-05-21).
#
# See docs/runbooks/rollback.md for the full procedure incl. schema +
# model rollback prerequisites.
set -euo pipefail

FULL_MODE=0
ASSUME_YES=0
TARGET_ARG=""
while [ $# -gt 0 ]; do
    case "$1" in
        --full) FULL_MODE=1 ;;
        -y|--yes) ASSUME_YES=1 ;;   # DEP-7: skip the confirm prompt (alerts/automation)
        -*) echo "unknown flag: $1" >&2; exit 64 ;;
        *) TARGET_ARG="$1" ;;
    esac
    shift
done

DEPLOY_ROOT="/opt/sibyl"
RELEASES_DIR="$DEPLOY_ROOT/releases"
CURRENT_LINK="$DEPLOY_ROOT/current"
DEPLOY_LOG="$DEPLOY_ROOT/deploy.log"

# User-scope units restarted in --full mode. Globs are evaluated
# against `systemctl --user list-units --no-legend --all '<glob>'`
# so adding a new sibyl-paper-* / sibyl-dx-* / sibyl-festina-* unit
# is auto-picked up without editing this list.
FULL_RESTART_GLOBS=(
    "sibyl-paper-*.service"
    "sibyl-dx-*.service"
    "sibyl-festina-*.service"
    "sibyl-copy-trader.service"
    "sibyl-equities-paper.service"
    "sibyl-equities-v8c-paper.service"
)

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

if [ -n "$TARGET_ARG" ]; then
    TARGET="$RELEASES_DIR/$TARGET_ARG"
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
if [ "$ASSUME_YES" = "1" ]; then
    echo "Proceeding (-y / non-interactive)."
else
    read -rp "Continue? [y/N] " confirm
    if [ "$confirm" != "y" ] && [ "$confirm" != "Y" ]; then
        echo "Aborted."
        exit 0
    fi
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

# ── --full mode: cascade restart to paper / DX / festina / copy-trader ──
if [ "$FULL_MODE" = "1" ]; then
    echo ""
    echo "=== --full mode: restarting user-scope units ==="
    log "FULL mode: cascading restart to user-scope units"

    units_to_restart=()
    for glob in "${FULL_RESTART_GLOBS[@]}"; do
        # systemctl --user runs as the sibyl user; if we're rolling back
        # via sudo (root), prefix with `su sibyl -c '...'`.
        while IFS= read -r unit; do
            [ -n "$unit" ] && units_to_restart+=("$unit")
        done < <(sudo -u sibyl systemctl --user list-units --no-legend --all "$glob" 2>/dev/null | awk '{print $1}')
    done

    if [ "${#units_to_restart[@]}" -eq 0 ]; then
        echo "  (no matching user-scope units found)"
    else
        echo "  Restarting ${#units_to_restart[@]} unit(s):"
        for u in "${units_to_restart[@]}"; do
            echo "    $u"
        done
        # Batch restart — one command, parallel internally.
        sudo -u sibyl systemctl --user restart "${units_to_restart[@]}" 2>&1 | tee -a "$DEPLOY_LOG"

        # Wait for them to settle, then report any failures.
        sleep 5
        failed=()
        for u in "${units_to_restart[@]}"; do
            state=$(sudo -u sibyl systemctl --user is-active "$u" 2>&1)
            if [ "$state" != "active" ]; then
                failed+=("$u ($state)")
            fi
        done

        if [ "${#failed[@]}" -gt 0 ]; then
            log "FULL rollback: ${#failed[@]} unit(s) failed to restart cleanly"
            echo ""
            echo "WARNING: Some units did not return to active:"
            for f in "${failed[@]}"; do
                echo "  $f"
            done
            echo "Inspect: journalctl --user -u <unit> -n 30"
            exit 2
        fi
        log "FULL rollback: all ${#units_to_restart[@]} user-scope units active"
        echo "All ${#units_to_restart[@]} user-scope units back to active."
    fi
fi

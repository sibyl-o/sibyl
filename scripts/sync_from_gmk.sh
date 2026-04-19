#!/usr/bin/env bash
# Pull canonical state + logs from GMK to this Mac.
#
# Run manually after a GMK-driven change, or schedule via launchd/cron
# locally. Pulls runtime artifacts the operator wants local visibility
# into without ssh'ing each time.
#
# What we sync (one-way, GMK→Mac):
#   - Festina ledger (paper orders placed + fills)
#   - Festina artifact files (v7/insider/dark-pool/options-flow scores)
#   - Claude routine logs (morning health, post-execute, EOD PnL, meta)
#   - Paper trader state files (PnL, positions)
#   - Model artifacts trained on GMK (via registry.json diff)
#
# What we DON'T sync:
#   - Source code (flows Mac → GMK via git push/pull, not the other way)
#   - Database (Postgres stays on GMK; read via sibyl db or dashboard)
#   - systemd unit files (flow Mac → GMK via rsync during deploy)

set -euo pipefail

REPO_ROOT="${REPO_ROOT:-/Users/dro/rice/sibyl}"
GMK="${GMK_HOST:-gmk}"
GMK_REPO="/home/sibyl/sibyl"
LOCAL_SYNC_ROOT="$REPO_ROOT/.gmk-sync"
mkdir -p "$LOCAL_SYNC_ROOT"

echo "[sync] GMK=$GMK repo=$REPO_ROOT local=$LOCAL_SYNC_ROOT"

# 1. Festina artifacts (predictions JSON files)
rsync -aq --delete \
    "$GMK:$GMK_REPO/data/festina/" \
    "$LOCAL_SYNC_ROOT/festina-artifacts/" \
    && echo "  ✓ festina artifacts → .gmk-sync/festina-artifacts/"

# 2. Festina order ledger (JSONL, append-only)
rsync -aq \
    "$GMK:$GMK_REPO/data/festina_order_ledger.jsonl" \
    "$LOCAL_SYNC_ROOT/" 2>/dev/null \
    && echo "  ✓ festina ledger → .gmk-sync/festina_order_ledger.jsonl" \
    || echo "  (no ledger yet — first live execute hasn't fired)"

# 3. Claude routine logs (daily outputs)
rsync -aq --delete \
    "$GMK:/home/sibyl/claude-routines/logs/" \
    "$LOCAL_SYNC_ROOT/claude-routines/" 2>/dev/null \
    && echo "  ✓ claude-routines logs → .gmk-sync/claude-routines/" \
    || echo "  (no claude routines yet — CLI install pending)"

# 4. Paper trader state sidecars (PnL snapshots)
rsync -aq \
    --include='paper_*_state.json' \
    --include='supervisor_state.json' \
    --include='dx_paper_*_checkpoint.json' \
    --exclude='*' \
    "$GMK:$GMK_REPO/data/" \
    "$LOCAL_SYNC_ROOT/paper-state/" \
    && echo "  ✓ paper state → .gmk-sync/paper-state/"

# 5. Model registry diff — which models has GMK trained that we don't have?
ssh "$GMK" "ls $GMK_REPO/models/ 2>/dev/null" | sort > /tmp/gmk_models.txt
ls "$REPO_ROOT/models/" 2>/dev/null | sort > /tmp/local_models.txt
NEW_ON_GMK=$(comm -23 /tmp/gmk_models.txt /tmp/local_models.txt || true)
if [ -n "$NEW_ON_GMK" ]; then
    echo "  ⚠️  models on GMK not present locally:"
    echo "$NEW_ON_GMK" | sed 's/^/      /'
    echo "      (run 'rsync -aq $GMK:$GMK_REPO/models/<name> $REPO_ROOT/models/' to pull)"
else
    echo "  ✓ model registry in sync"
fi
rm -f /tmp/gmk_models.txt /tmp/local_models.txt

# 6. Systemd unit list (for audit / drift detection)
ssh "$GMK" 'ls ~/.config/systemd/user/ | grep sibyl' > "$LOCAL_SYNC_ROOT/gmk-systemd-units.txt"
echo "  ✓ systemd unit list → .gmk-sync/gmk-systemd-units.txt"

# 7. Timer schedule snapshot
ssh "$GMK" 'systemctl --user list-timers --all --no-pager' > "$LOCAL_SYNC_ROOT/gmk-timers.txt"
echo "  ✓ timer schedule → .gmk-sync/gmk-timers.txt"

echo ""
echo "[sync] complete at $(date -u +%FT%TZ)"
echo "       view: open $LOCAL_SYNC_ROOT"

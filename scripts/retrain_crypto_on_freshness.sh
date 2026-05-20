#!/usr/bin/env bash
# Crypto retrain trigger — fires when a new BTC 1h bar lands.
#
# Mirrors retrain_equities_on_freshness.sh: poll a sentinel parquet's
# mtime, dispatch the trainer when it changes. Crypto cadence is much
# faster than equities (1h bars vs daily), so the cron polls every 1h
# and the trainer is the same `sibyl train crypto` invocation that the
# weekly retrain shell would call.
#
# Exit codes match the equities trigger:
#   0  no-op (no new bar) OR retrain dispatched ok
#   1  sentinel missing or retrain failed

set -euo pipefail

REPO=/home/sibyl/sibyl
SIBYL_BIN="$REPO/.venv/bin/sibyl"
SENTINEL="$REPO/data/crypto/BTC_1h.parquet"
STATE_DIR=/home/sibyl/claude-routines/state
STATE_FILE="$STATE_DIR/crypto_last_trigger.json"
LOG_DIR=/home/sibyl/claude-routines/logs
LOG="$LOG_DIR/retrain-crypto-trigger.log"
NEW_MODEL_DIR="$REPO/models/crypto_$(date -u +%Y%m%d_%H%M)"

mkdir -p "$STATE_DIR" "$LOG_DIR"

# shellcheck disable=SC1091
set -a; source /etc/sibyl/env 2>/dev/null; set +a
# shellcheck source=/home/sibyl/sibyl/scripts/lib/telegram_notify.sh
source "$REPO/scripts/lib/telegram_notify.sh" 2>/dev/null || true

log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }
notify() { command -v telegram_notify >/dev/null && telegram_notify "$1" "$2" || true; }

if [ ! -f "$SENTINEL" ]; then
    log "ERROR: sentinel missing: $SENTINEL"
    notify "sibyl crypto trigger: sentinel missing" "Expected $SENTINEL — crypto ingestion may be broken."
    exit 1
fi

CURRENT_MTIME=$(stat -c %Y "$SENTINEL")
LAST_MTIME=0
if [ -f "$STATE_FILE" ]; then
    LAST_MTIME=$(jq -r '.sentinel_mtime // 0' "$STATE_FILE" 2>/dev/null || echo 0)
fi

# Crypto retrains are expensive (multi-expert ensemble) and bars land
# hourly. To avoid retraining 24× per day for incremental data, only fire
# when ≥6h of new data has accumulated. Operator can manually run
# 'sibyl train crypto' for an immediate retrain.
DELTA=$((CURRENT_MTIME - LAST_MTIME))
MIN_DELTA=21600  # 6h
if [ "$DELTA" -lt "$MIN_DELTA" ]; then
    log "no-op: only ${DELTA}s since last trigger (threshold ${MIN_DELTA}s)"
    exit 0
fi

log "sentinel aged ${DELTA}s; dispatching crypto retrain to $NEW_MODEL_DIR"
mkdir -p "$NEW_MODEL_DIR"

if [ "${DRY_RUN:-0}" = "1" ]; then
    log "DRY_RUN=1: skipping retrain"
    OUTCOME=dry_run
    SUMMARY="DRY_RUN — would have invoked: sibyl train crypto"
elif "$SIBYL_BIN" train crypto --output "$NEW_MODEL_DIR" --val-window-days 90 2>&1 | tee -a "$LOG"; then
    OUTCOME=ok
    SUMMARY=$(grep -E "AUC|Brier|accuracy|Saved" "$LOG" | tail -5)
else
    OUTCOME=fail
    SUMMARY=$(tail -20 "$LOG")
fi

TRIGGERED_AT=$(date -u +%FT%TZ)
jq -n --argjson m "$CURRENT_MTIME" --arg t "$TRIGGERED_AT" --arg o "$OUTCOME" \
    '{sentinel_mtime: $m, triggered_at: $t, last_outcome: $o}' >"$STATE_FILE"

if [ "$OUTCOME" = fail ]; then
    notify "sibyl crypto retrain FAILED" "Tail:\n\`\`\`\n$SUMMARY\n\`\`\`"
    exit 1
fi
[ "$OUTCOME" = dry_run ] && exit 0

# ─── Commit-back stage ────────────────────────────────────────────────
# Phase B3 of plan 2026-05-18_v17-stack-comprehensive-fix-plan.md.
# Mirrors retrain_equities_taskflow.sh Stages 5+6: stage the new
# model dir + registry.json, sibyl-bot signed commit, push with
# 3-attempt exponential backoff. Without this, gmk accumulates 78+
# untracked model dirs and a permanently-modified registry.json
# working tree that confuses future pulls.
COMMIT_DIR_REL="${NEW_MODEL_DIR#$REPO/}"
cd "$REPO"
COMMIT_OK=0
git add "$COMMIT_DIR_REL" models/registry.json 2>&1 | tee -a "$LOG"
if git diff --cached --quiet -- "$COMMIT_DIR_REL" models/registry.json; then
    log "[commit-back] no changes to commit (training output was empty?)"
else
    if GIT_AUTHOR_NAME="sibyl-bot" GIT_AUTHOR_EMAIL="sibyl-bot@gmk.local" \
       GIT_COMMITTER_NAME="sibyl-bot" GIT_COMMITTER_EMAIL="sibyl-bot@gmk.local" \
       git -c commit.gpgsign=false commit -m "Auto-retrained $(basename "$NEW_MODEL_DIR"); status=experimental

Co-Authored-By: sibyl-bot <sibyl-bot@gmk.local>" 2>&1 | tee -a "$LOG"; then
        log "[commit-back] committed"
        DELAYS=(30 60 120)
        for attempt in 1 2 3; do
            log "[commit-back] push attempt $attempt/3"
            if git push origin HEAD 2>&1 | tee -a "$LOG"; then
                log "[commit-back] push success"
                COMMIT_OK=1
                break
            fi
            if [ "$attempt" -lt 3 ]; then
                # Try a pull-rebase before the next push (origin/main
                # may have advanced from a parallel commit-back).
                DELAY=${DELAYS[$((attempt - 1))]}
                log "[commit-back] push rejected; pull --rebase then retry in ${DELAY}s"
                git pull --rebase --autostash origin main 2>&1 | tee -a "$LOG" || true
                sleep "$DELAY"
            fi
        done
        if [ "$COMMIT_OK" -ne 1 ]; then
            log "[commit-back] all 3 push attempts failed — commit stays local"
            notify "sibyl crypto commit-back: push failed 3×" \
                "Local commit exists; push rejected. Operator action: ssh gmk + investigate."
        fi
    else
        log "[commit-back] commit failed (hook? signing?); skipping push"
    fi
fi

notify "sibyl crypto retrained" "Triggered $TRIGGERED_AT; output $NEW_MODEL_DIR.\n\`\`\`\n$SUMMARY\n\`\`\`"
exit 0

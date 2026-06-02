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
# ADR-011 Phase 1: registry.json is gitignored and PostgreSQL is the registry
# source of truth (SIBYL_REGISTRY_BACKEND=pg) — the prod box no longer commits
# registry churn to its own main. The trainer already registered the model via
# the backend; here we just regenerate the gitignored convenience file (no-op
# under json; materialized from PG under pg) for the direct-file readers.
cd "$REPO"
"$SIBYL_BIN" model export-json 2>&1 | tee -a "$LOG" \
    || log "[registry] export-json failed (non-fatal; PG remains source of truth)"

notify "sibyl crypto retrained" "Triggered $TRIGGERED_AT; output $NEW_MODEL_DIR.\n\`\`\`\n$SUMMARY\n\`\`\`"
exit 0

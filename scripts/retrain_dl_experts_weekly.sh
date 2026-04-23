#!/usr/bin/env bash
# Weekly DL-expert retrain on GMK's Radeon 780M iGPU.
#
# Trains a small batch of deep-learning members of the crypto ensemble —
# historically the Radeon 780M sits at 0% utilization while 12 of 16 CPU
# cores are idle. This script refreshes the DL experts so their weights
# reflect the latest data whenever an operator promotes them into the
# v17+ crypto stack.
#
# Opt-in: enable via `systemctl --user enable --now sibyl-retrain-dl-experts.timer`.
# Default timer is NOT wired because these experts aren't yet in the
# production crypto v16b model — retraining them is speculative work.
#
# Logs: /home/sibyl/claude-routines/logs/retrain-dl-experts-$(date).log
# Time budget: ~2-4h on ROCm for the 3-module set.

set -euo pipefail

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
DATE=$(date -u +%F)
LOG="$LOGDIR/retrain-dl-experts-$DATE.log"

cd /home/sibyl/sibyl
set -a; source /etc/sibyl/env 2>/dev/null || true; set +a

SIBYL=/home/sibyl/sibyl/.venv/bin/sibyl

# Keep the member set small — adding all 7 would exceed the 4GB VRAM
# on the 780M. PatchTST + Mamba + TFT is a meaningful subset.
echo "[dl-retrain] starting $DATE" | tee -a "$LOG"
"$SIBYL" train crypto --patch-tst --mamba --tft \
    --target outcome \
    >> "$LOG" 2>&1
RC=$?
echo "[dl-retrain] finished rc=$RC $(date -u +%FT%TZ)" | tee -a "$LOG"

# Alert Slack on failure so a quiet regression doesn't go unnoticed.
if [[ $RC -ne 0 && -n "${SLACK_WEBHOOK_URL:-}" ]]; then
    MSG=":warning: Sibyl DL-expert retrain failed on $(hostname) (rc=$RC). Check $LOG."
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$MSG")
    curl -sS -o /dev/null -X POST -H 'Content-type: application/json' \
        --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || true
fi

exit $RC

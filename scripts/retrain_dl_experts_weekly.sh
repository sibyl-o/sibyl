#!/usr/bin/env bash
# Weekly DL-expert retrain on GMK.
#
# Refreshes the 5-member v17 crypto DL cohort (TFT / Mamba / iTransformer /
# KAN / WaveNet) so their weights track the latest data and stay counted by
# the ADR-005 gate (count_dl_experts) + scored by the crypto tournament.
#
# WIRING FIX (2026-06-01): this script previously ran
#   `sibyl train crypto --patch-tst --mamba --tft`
# which trains DL modules as SUB-EXPERTS bundled into ONE crypto ensemble
# model (registered as a single crypto_<ver> entry, NOT dl_expert-tagged).
# That does NOT populate the gate's 5-member cohort — the gate counts
# standalone registry entries tagged ["dl_expert"], which only
# train_crypto_v17_cohort.py produces (it calls train_and_register per arch,
# each tagged dl_expert). So the weekly batch was speculative work that never
# reached the gate. Now it runs the cohort trainer directly.
#
# Opt-in: enable via `systemctl --user enable --now sibyl-retrain-dl-experts.timer`.
#
# Logs: /home/sibyl/claude-routines/logs/retrain-dl-experts-$(date).log
# Time budget: ~5-6h CPU for all 5 archs (sequential).

set -euo pipefail

LOGDIR=/home/sibyl/claude-routines/logs
mkdir -p "$LOGDIR"
DATE=$(date -u +%F)
LOG="$LOGDIR/retrain-dl-experts-$DATE.log"

cd /home/sibyl/sibyl
set -a; source /etc/sibyl/env 2>/dev/null || true; set +a

PY=/home/sibyl/sibyl/.venv/bin/python

# CPU-forced + thread-capped + niced so the retrain never starves the live
# paper traders. XGBoost-on-AMD/ROCm silently falls back to CPU anyway, and
# the torch DL trainers have no forward-pass probe — forcing CPU is the stable
# path (a ROCm HIP-kernel failure on Mamba/KAN would otherwise silently drop
# that arch from the cohort, under-counting the gate). Cohort trainer caps
# samples (--max-samples) + per-arch processes to avoid the 2026-05-21 OOM.
export SIBYL_DEVICE=cpu CUDA_VISIBLE_DEVICES="" HIP_VISIBLE_DEVICES=""
export OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 NUMEXPR_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4

echo "[dl-retrain] starting $DATE (v17 cohort, CPU)" | tee -a "$LOG"
nice -n 10 "$PY" scripts/train_crypto_v17_cohort.py \
    --overwrite --max-samples 150000 --json \
    >> "$LOG" 2>&1
RC=$?
echo "[dl-retrain] finished rc=$RC $(date -u +%FT%TZ)" | tee -a "$LOG"

# Sanity: confirm the gate still sees 5 dl_experts after the retrain.
if [[ $RC -eq 0 ]]; then
    N=$("$PY" -c "from sibyl.learning.adr005_gate import count_dl_experts as c; print(c())" 2>/dev/null || echo "?")
    echo "[dl-retrain] count_dl_experts=$N (expect 5)" | tee -a "$LOG"
fi

# Alert Slack on failure so a quiet regression doesn't go unnoticed.
if [[ $RC -ne 0 && -n "${SLACK_WEBHOOK_URL:-}" ]]; then
    MSG=":warning: Sibyl DL-expert retrain failed on $(hostname) (rc=$RC). Check $LOG."
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$MSG")
    curl -sS -o /dev/null -X POST -H 'Content-type: application/json' \
        --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || true
fi

exit $RC

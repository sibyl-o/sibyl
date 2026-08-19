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
# OOM FIX (2026-07-21, OPS #2289): the 2026-06-01 rewrite ran ONE
# `train_crypto_v17_cohort.py` invocation that trained all 5 archs in a SINGLE
# Python process. run_cohort() is an in-process `for arch` loop, so each arch's
# torch/numpy working set (the (n_samples x lookback x n_features) sequence
# tensors + autograd buffers) stacks on top of the previous arch's — nothing is
# returned to the OS until the process exits. The working set climbed past the
# unit's MemoryMax=12G cgroup cap and was OOM-killed mid-run on 2026-07-19, the
# SAME failure mode the 2026-05-21 incident hit at a 73 GB working set. The
# PR #573 commit message claimed "the trainer's per-arch processes avoid the
# OOM", but the trainer has no such isolation.
#
# This script now provides that isolation itself, using the driver's
# purpose-built --samples-cache / --samples-only / single-`--arch` flags:
#   1. generate the labeled sample frame ONCE into a cache, then
#   2. train each arch in its OWN process, reading that cache.
# Process exit is the only reliable way to hand a torch/numpy working set back
# to the OS, so per-arch peak = one arch's training (well under 12G), never the
# running sum of all five. Paying sample-gen once (not once per arch) keeps the
# run inside the 6h TimeoutStartSec.
#
# Opt-in: enable via `systemctl --user enable --now sibyl-retrain-dl-experts.timer`.
#
# Logs: /home/sibyl/claude-routines/logs/retrain-dl-experts-$(date).log
# Time budget: ~5-6h CPU for all 5 archs (sequential; sample-gen runs once).
#
# Operability/test seams (all default to production values — behaviour is
# unchanged when unset): SIBYL_DL_COHORT_{PY,LOGDIR,CACHE_DIR,MAX_SAMPLES,ENV}.

set -euo pipefail

LOGDIR="${SIBYL_DL_COHORT_LOGDIR:-/home/sibyl/claude-routines/logs}"
mkdir -p "$LOGDIR"
DATE=$(date -u +%F)
LOG="$LOGDIR/retrain-dl-experts-$DATE.log"

# Run from the repo root (where the relative driver path resolves). Derived
# from the script's own location rather than hard-coded, so it is correct from
# any checkout (systemd's WorkingDirectory already points here in production).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."
ENVFILE="${SIBYL_DL_COHORT_ENV:-/etc/sibyl/env}"
set -a
# shellcheck disable=SC1090
source "$ENVFILE" 2>/dev/null || true
set +a

PY="${SIBYL_DL_COHORT_PY:-/home/sibyl/sibyl/.venv/bin/python}"

# The 5 v17 cohort architectures. Mirrors
# sibyl.domains.crypto.cohort_training.SUPPORTED_ARCHITECTURES; the post-run
# count_dl_experts check (expect 5) catches any drift from this list.
ARCHES=(tft mamba itransformer kan wavenet)

# Row cap applied AFTER generate_samples, per arch (see the driver's
# --max-samples help). Sized for training-time headroom under the 6h→9h
# TimeoutStartSec budget, against the BINDING arch (wavenet, lookback=60).
#
# OOM FIX (2026-07-26, OPS #2408): the default was 150000 — the driver help's
# sizing for a 30 GB cap, copied in on 2026-06-01, NOT this unit's 12G cap at
# the time (now 24G since 2026-07-29, OPS #1493). 40000 was derived against
# wavenet (lookback=60, 2x tft per-sample sequence memory): formula from the
# driver help (samples x lookback x 214 features x 4 bytes x 3-4x torch
# buffers) gives 6.2-8.2 GB at 40000 — well under both the old 12G and the
# current 24G cap.
#
# TIMEOUT FIX (2026-08-19, OPS #2909): the binding constraint is no longer
# memory but TRAINING TIME. The sample-gen step (--samples-only) grows as the
# parquet accumulates; each per-arch train takes ~1h CPU. 40000 keeps the wall
# clock inside the 9h TimeoutStartSec. DO NOT raise MAX_SAMPLES to exploit the
# 24G headroom without also verifying the full run completes in < 7h and
# revising the TimeoutStartSec comment above accordingly.
MAX_SAMPLES="${SIBYL_DL_COHORT_MAX_SAMPLES:-40000}"

# Sample-frame cache on REAL disk. NOT under /tmp: gmk's /tmp is tmpfs, whose
# pages are charged to this unit's memory cgroup and would eat into MemoryMax.
# /var/tmp is a normal on-disk filesystem on Debian. Generated once, shared by
# every per-arch process, removed on exit.
CACHEDIR="${SIBYL_DL_COHORT_CACHE_DIR:-/var/tmp/sibyl-dl-cohort}"
mkdir -p "$CACHEDIR"
CACHE="$CACHEDIR/samples-$DATE.parquet"
cleanup() { rm -f "$CACHE"; }
trap cleanup EXIT

# CPU-forced + thread-capped + niced so the retrain never starves the live
# paper traders. XGBoost-on-AMD/ROCm silently falls back to CPU anyway, and
# the torch DL trainers have no forward-pass probe — forcing CPU is the stable
# path (a ROCm HIP-kernel failure on Mamba/KAN would otherwise silently drop
# that arch from the cohort, under-counting the gate).
export SIBYL_DEVICE=cpu CUDA_VISIBLE_DEVICES="" HIP_VISIBLE_DEVICES=""
export OMP_NUM_THREADS=4 MKL_NUM_THREADS=4 NUMEXPR_NUM_THREADS=4 OPENBLAS_NUM_THREADS=4

echo "[dl-retrain] starting $DATE (v17 cohort, CPU, per-arch isolated)" | tee -a "$LOG"

RC=0
RUN_START=$(date +%s)

# Step 1 — generate the labeled sample frame ONCE into the cache. --samples-only
# exits before training (and before the --max-samples trim, so the cache holds
# the full frame; each arch trims on load). If this fails, no arch can train.
# Elapsed time is logged on completion so future SIGTERM trips (OPS #2909) can
# tell whether sample-gen or a specific arch consumed the budget.
STEP_START=$(date +%s)
echo "[dl-retrain] warming sample cache: $CACHE" | tee -a "$LOG"
if nice -n 10 "$PY" scripts/train_crypto_v17_cohort.py \
        --samples-only --samples-cache "$CACHE" --json \
        >> "$LOG" 2>&1; then
    WARM_ELAPSED=$(( $(date +%s) - STEP_START ))
    echo "[dl-retrain] sample-cache warm done in ${WARM_ELAPSED}s (total elapsed: $(( $(date +%s) - RUN_START ))s)" | tee -a "$LOG"
    # Step 2 — train each arch in its OWN process (memory released on exit).
    # A single arch failing is logged and does NOT abort the loop: dropping the
    # other 4 would under-count the gate. Any failure flips RC to 1 so the
    # Slack alert fires and the trip surfaces.
    for arch in "${ARCHES[@]}"; do
        ARCH_START=$(date +%s)
        echo "[dl-retrain] training arch=$arch (isolated process, total elapsed: $(( $(date +%s) - RUN_START ))s)" | tee -a "$LOG"
        if nice -n 10 "$PY" scripts/train_crypto_v17_cohort.py \
                --arch "$arch" --overwrite \
                --samples-cache "$CACHE" --max-samples "$MAX_SAMPLES" --json \
                >> "$LOG" 2>&1; then
            ARCH_ELAPSED=$(( $(date +%s) - ARCH_START ))
            echo "[dl-retrain] arch=$arch OK in ${ARCH_ELAPSED}s" | tee -a "$LOG"
        else
            arch_rc=$?
            ARCH_ELAPSED=$(( $(date +%s) - ARCH_START ))
            echo "[dl-retrain] arch=$arch FAILED rc=$arch_rc after ${ARCH_ELAPSED}s (continuing)" | tee -a "$LOG"
            RC=1
        fi
    done
else
    echo "[dl-retrain] FATAL: sample-cache warm failed; aborting before training" | tee -a "$LOG"
    RC=1
fi

echo "[dl-retrain] finished rc=$RC $(date -u +%FT%TZ)" | tee -a "$LOG"

# Sanity: report how many dl_experts the gate sees after the retrain. Always
# run it (even on partial failure) so a dropped arch is visible in the log.
N=$("$PY" -c "from sibyl.learning.adr005_gate import count_dl_experts as c; print(c())" 2>/dev/null || echo "?")
echo "[dl-retrain] count_dl_experts=$N (expect 5)" | tee -a "$LOG"

# Alert Slack on failure so a quiet regression doesn't go unnoticed.
if [[ $RC -ne 0 && -n "${SLACK_WEBHOOK_URL:-}" ]]; then
    MSG=":warning: Sibyl DL-expert retrain failed on $(hostname) (rc=$RC). Check $LOG."
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$MSG")
    curl -sS -o /dev/null -X POST -H 'Content-type: application/json' \
        --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || true
fi

exit $RC

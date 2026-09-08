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
# run inside the unit's TimeoutStartSec=36000 (10h). NB this line still claimed
# 6h for a week after OPS #2894 raised it — hence the shell test that
# cross-checks every TimeoutStartSec figure here against the unit file.
#
# Opt-in: enable via `systemctl --user enable --now sibyl-retrain-dl-experts.timer`.
#
# Logs: /home/sibyl/claude-routines/logs/retrain-dl-experts-$(date).log
# Time budget: ~5-6h CPU for all 5 archs (sequential; sample-gen runs once).
#
# Operability/test seams (all default to production values — behaviour is
# unchanged when unset): SIBYL_DL_COHORT_{PY,LOGDIR,CACHE_DIR,MAX_SAMPLES,ENV,
# SAMPLEGEN_TIMEOUT,ARCH_TIMEOUT,MAX_INPUT_BARS}.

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
# --max-samples help). Sized against the BINDING arch (wavenet, lookback=60),
# not a flat rescale of any single cap value — re-derive against wavenet if
# either MemoryMax or the arch's lookback changes.
#
# OOM FIX (2026-07-26, OPS #2408): the default was 150000 — the driver help's
# sizing for a 30 GB cap, copied in on 2026-06-01. The FIRST arch (tft)
# OOM-killed the unit on 2026-07-26 under the then-12G MemoryMax. A flat
# `150000 * (12/30) = 60000` rescale is NOT actually safe: using the driver
# help's own documented formula (samples x lookback x 214 features x 4 bytes,
# multiplied 3-4x for torch buffers), wavenet at 60000 samples lands at
# 9.2-12.3 GB — at or over the 12G cap, with ~zero headroom. 40000 gives
# wavenet 6.2-8.2 GB: real headroom.
#
# NOTE (2026-07-29): MemoryMax was bumped to 24G (OPS #2504 / incident #1493,
# mamba peaked at 12G + 10.1G swap). 40000 is now conservative but still
# correct — raising MAX_SAMPLES increases training time and risks the timeout
# (OPS #2894); do NOT increase it without also rederiving the per-phase
# timeouts below and confirming the unit's TimeoutStartSec is still safe.
MAX_SAMPLES="${SIBYL_DL_COHORT_MAX_SAMPLES:-40000}"

# Per-phase wall-clock caps (seam-overridable for tests and offline runs).
# Without inner guards, a single hanging arch consumed the full 6h systemd
# budget and SIGTERM'd the whole unit, leaving later arches untrained
# (OPS #2894, 2026-08-16). These caps fire before systemd's TimeoutStartSec
# so the shell loop's fail-soft (flip RC=1 + Slack alert + continue) takes
# effect instead.
#
# Sizing: sample-gen is paid once and should finish in < 1h on the current
# data dir; each arch gets 90 min (5 × 90 min = 7.5h training). Worst-case
# total with -k 120 grace: 1h sample-gen + 5 × (90 min + 2 min) = ~8.7h,
# well inside TimeoutStartSec=36000 (10h). Raise these only in step with
# actual arch timing data; do NOT raise without updating TimeoutStartSec.
SAMPLEGEN_TIMEOUT="${SIBYL_DL_COHORT_SAMPLEGEN_TIMEOUT:-3600}"
ARCH_TIMEOUT="${SIBYL_DL_COHORT_ARCH_TIMEOUT:-5400}"

# Input-bar limit for the --samples-only cache-warm step (OPS #2877).
#
# Without this cap, generate_samples walks every bar in the dataset, so the
# warm step grows O(N_bars) as ingest accumulates and eventually blows its
# deadline. THE DEADLINE THAT BINDS IS SAMPLEGEN_TIMEOUT (3600s) above, not
# TimeoutStartSec — OPS #2894 moved the systemd cap to 10h and put a 1h
# per-phase cap on this step, so the warm step now has ~6x LESS budget than
# the 6h this fix was originally argued against. Everything below is derived
# against 3600s.
#
# ---- timing, with provenance ----
# MEASURED (2026-05-18, gmk CPU; recorded in the comment at
# sample_generation.py's per-asset re-load, which exists because of that same
# incident): BTC sample-gen over 54K bars took ~3h, and ETH crashed at 10:50Z
# after BTC had taken 3h. That is the ONLY sample-gen timing this repo
# records. It gives a per-asset rate of
#   10800s / 54000 bars = 0.20 s/bar
# ---- 0.20 s/bar IS FALSIFIED. Do not budget on it. ----
# The 2026-09-06 run below completed the UNCAPPED warm step in 3204s over
# 2 x 58,576 = 117,152 bars. At 0.20 s/bar that same work is 23,430s = 6.5h,
# which SAMPLEGEN_TIMEOUT (3600s) would have killed at the one-hour mark.
# It did not get killed. So 0.20 s/bar cannot describe this input on this host,
# and an earlier draft of this block budgeting on it "for conservatism" was
# substituting a different, already-refuted measurement — the ADR-028 failure
# mode, not prudence. A pessimistic number is only conservative while it is
# still admissible.
#
# The two rates differ ~7.4x on one host four months apart (0.20 in May,
# 0.0273 here). THAT is an open finding, not a safety margin: until it is
# reconciled we do not know whether the May figure was a different code path,
# a cold cache, host contention, or simply wrong. Reconcile it by re-running
# the May method on today's host; do not launder it into a budget.
#
# EXTRAPOLATED from the LIVE rate (0.0273 s/bar), which is the only rate this
# input has actually exhibited:
#   capped, 2 assets x 6000 bars : 2 x 6000 x 0.0273 = ~328s = ~5.5 min
#                                  -> fits 3600s with ~91% margin.
# If the May rate ever turns out to be the honest one for some other input
# shape, 6000 bars still lands at 2400s and still fits. The cap is safe under
# BOTH rates, which is why nothing here depends on resolving the 7.4x first.
# MEASURED (2026-09-06, gmk, `journalctl -u sibyl-retrain-dl-experts.service`)
# — the live UNCAPPED warm step, which is the run this cap exists to bound:
#   03:06:19  warming sample cache: /var/tmp/sibyl-dl-cohort/samples-2026-09-06
#   03:59:43  training arch=tft          -> warm step = 53m24s = 3204s
#   04:42:00  finished rc=0              -> whole run  = 95m41s
# 3204s against SAMPLEGEN_TIMEOUT=3600s is **89% of the cap, with the input
# unbounded and growing**. That is the number that makes this fix urgent
# rather than tidy: the step has not failed since OPS #2894 raised the caps,
# it is simply close, and nothing in the run reports how close.
#
# That run implies ~0.027 s/bar (2 assets x ~58.5K bars), ~7x FASTER than the
# 2026-05-18 rate above. Both are real measurements on the same host four
# months apart; the gap is not reconciled here and one of them is the wrong
# basis for a budget. The 40-min figure above therefore stands DELIBERATELY on
# the SLOWER rate: if 0.20 s/bar is stale the true capped warm step is nearer
# 5-6 min and the margin is simply larger, whereas sizing on the faster rate
# would leave no headroom if the slower one is the honest one.
#
# DROPPED as unsourced: the earlier "6000 bars -> ~13 min" and "5 arch
# trainings at ~36 min each" figures appear nowhere but the patch that added
# them. The second is contradicted outright by the 2026-09-06 journal: all
# five arches took 42m17s TOTAL (tft 29s, mamba 29m55s, itransformer 8m51s,
# kan 1m48s, wavenet 1m14s), not ~3h, and only mamba is long.
# Per-arch training time is left to ARCH_TIMEOUT above (90 min each), which is
# OPS #2894's budget, not this fix's claim.
#
# ---- row sizing (corrected for #2154) ----
# `max_bars` counts LABELED bars: generate_samples sets
# start_idx = max(90, n - max_bars), and the loop ends at n - min(expiry_days)
# (= 24 hourly bars for the 1d expiry), so 6000 yields ~5976 labeled bars.
# Each labeled bar emits one row per (asset, strike, expiry):
#   rows_per_bar = n_assets × n_strikes × n_expiries = 2 × 3 × 3 = 18
#   rows_at_6000 = 5976 × 18 ≈ 107.6K   (before the NaN-dropna)
# We need MAX_SAMPLES (40000) rows to SURVIVE dropna, so 6000 bars tolerates
# up to 1 - 40000/107600 ≈ 63% attrition. At the ~30% attrition assumed when
# this was first sized, the minimum is 40000 / (18 × 0.7) ≈ 3175 labeled bars,
# so 6000 carries ~1.9x headroom.
#
# That `× n_assets` is only legitimate as of #2154. The trim it feeds
# (`--max-samples`, a tail slice) used to run on an ASSET-MAJOR frame, so it
# kept the last asset rather than the newest rows and discarded BTC almost
# entirely — the arithmetic multiplied in an asset count the trim then threw
# away. train_crypto_v17_cohort.py now sorts by `as_of` before trimming, which
# is what makes 18 (not 9) the right divisor here.
#
# ---- what 6000 costs, and when to raise it (this is a MODELING choice) ----
# Bars are hourly, so 6000 bars ≈ 250 days ≈ 8 months of history per asset,
# against ~6.7 years unbounded. Given up: multi-cycle regime coverage — one
# seasonal stretch, not a halving cycle or a full bear market.
# BUT the binding constraint on what the experts actually SEE is MAX_SAMPLES,
# not this: after the per-arch trim, 40000 rows / 18 ≈ 2222 bars ≈ 93 days.
# Raising MAX_INPUT_BARS ALONE buys nothing — it generates rows the trim then
# discards, and costs warm-step wall clock against the 3600s cap. The 6000/2222
# gap is deliberate headroom for dropna attrition, not usable history.
# Raise it only:
#   * together with MAX_SAMPLES (itself capped by MemoryMax — see the wavenet
#     derivation above) if the evidence is that ~93 days of context is too
#     short: a cohort run where val loss is still improving at the end of the
#     window, or an out-of-regime failure the current window cannot represent;
#   * or on its own if the panel has gone sparse enough that 6000 bars stops
#     yielding 40000 post-dropna rows — the driver's "samples: n_rows=" log is
#     the check, and the symptom is n_rows drifting toward MAX_SAMPLES.
# Re-derive the 40-min warm budget above against 3600s before either.
MAX_INPUT_BARS="${SIBYL_DL_COHORT_MAX_INPUT_BARS:-6000}"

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
# Arches cut off by `timeout` rather than failing on their own merits.
# Declared before use so `set -u` is satisfied when nothing timed out.
TIMED_OUT=()

# Step 1 — generate the labeled sample frame ONCE into the cache. --samples-only
# exits before training (and before the --max-samples trim, so the cache holds
# the full frame; each arch trims on load). If this fails, no arch can train.
echo "[dl-retrain] warming sample cache: $CACHE (max_input_bars=$MAX_INPUT_BARS)" | tee -a "$LOG"
if timeout -k 120 "$SAMPLEGEN_TIMEOUT" nice -n 10 "$PY" scripts/train_crypto_v17_cohort.py \
        --samples-only --samples-cache "$CACHE" \
        --max-input-bars "$MAX_INPUT_BARS" --json \
        >> "$LOG" 2>&1; then
    # Step 2 — train each arch in its OWN process (memory released on exit).
    # A single arch failing is logged and does NOT abort the loop: dropping the
    # other 4 would under-count the gate. Any failure flips RC to 1 so the
    # Slack alert fires and the trip surfaces.
    for arch in "${ARCHES[@]}"; do
        echo "[dl-retrain] training arch=$arch (isolated process)" | tee -a "$LOG"
        if timeout -k 120 "$ARCH_TIMEOUT" nice -n 10 "$PY" scripts/train_crypto_v17_cohort.py \
                --arch "$arch" --overwrite \
                --samples-cache "$CACHE" --max-samples "$MAX_SAMPLES" --json \
                >> "$LOG" 2>&1; then
            echo "[dl-retrain] arch=$arch OK" | tee -a "$LOG"
        else
            arch_rc=$?
            # Distinguish "we cut it off" from "it broke". GNU timeout exits
            # 124 when the deadline SIGTERM fires, and the shell reports 137
            # (128+9) when the `-k` grace SIGKILL is what finally landed. Both
            # mean the arch WEDGED — a different diagnosis and a different fix
            # (raise ARCH_TIMEOUT / find the hang) from a trainer error, which
            # exits with the driver's own non-zero rc. Without the label an
            # operator reads "FAILED rc=124" and goes looking for a traceback
            # the log does not contain. RC/continue semantics are identical.
            if [[ $arch_rc -eq 124 || $arch_rc -eq 137 ]]; then
                echo "[dl-retrain] arch=$arch TIMED OUT (wedged) after ${ARCH_TIMEOUT}s rc=$arch_rc (continuing)" | tee -a "$LOG"
                TIMED_OUT+=("$arch")
            else
                echo "[dl-retrain] arch=$arch FAILED rc=$arch_rc (continuing)" | tee -a "$LOG"
            fi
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
    if [[ ${#TIMED_OUT[@]} -gt 0 ]]; then
        MSG=":warning: Sibyl DL-expert retrain on $(hostname): ${#TIMED_OUT[@]} arch(es) TIMED OUT (wedged) after ${ARCH_TIMEOUT}s — ${TIMED_OUT[*]} (rc=$RC). Check $LOG."
    fi
    PAYLOAD=$(python3 -c "import json,sys;print(json.dumps({'text':sys.stdin.read()}))" <<< "$MSG")
    curl -sS -o /dev/null -X POST -H 'Content-type: application/json' \
        --data "$PAYLOAD" "$SLACK_WEBHOOK_URL" 2>/dev/null || true
fi

exit $RC

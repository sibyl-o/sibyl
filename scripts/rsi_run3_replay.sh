#!/usr/bin/env bash
# Run-3 REPLAY driver (2026-08-15 replay-for-persistence protocol §3).
#
# Re-runs all 12 shards bit-identically against ATTEMPT 3's OWN geometry —
# never rebuilds it — writing artifact+result pickles to a separate replay/
# directory so attempt-3 files are read-only from here on. After completion,
# adjudicate with:
#
#   .venv/bin/python scripts/rsi_pool_verdict.py "$OUT_DIR/replay" \
#       --verify-against "$OUT_DIR"
#
# set -e traps handled deliberately (#1826 panel, verified by experiment):
# `var=$(ls ... | wc -l)` DIES under pipefail when the glob is empty, and a
# bare `wait $pid` on a failed shard aborts the driver mid-collection — both
# patterns are avoided below (find-based counting; `wait || rc=$?`).
#
# Usage (gmk):  bash scripts/rsi_run3_replay.sh
set -euo pipefail

PY="${PY:-.venv/bin/python}"
OUT_DIR="${OUT_DIR:-data/research/rsi_run3}"
REPLAY_DIR="$OUT_DIR/replay"
N_SHARDS=12
REPS_TOTAL=200

LOCK="$OUT_DIR/.replay.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[replay] ABORT: another replay holds $LOCK" >&2
  exit 1
fi

# Preconditions: attempt 3 must be COMPLETE — the exact shard index set
# {0..N-1} for artifacts AND stdout summaries (the cross-check inputs), not
# just a count of 12 (#1826 panel).
for s in $(seq 0 $((N_SHARDS - 1))); do
  if [ ! -f "$OUT_DIR/rsi_canary_null_${s}.artifact.pkl" ]; then
    echo "[replay] ABORT: attempt 3 incomplete — missing artifact for shard $s" >&2
    exit 1
  fi
  if [ ! -f "$OUT_DIR/shard_${s}.out" ]; then
    echo "[replay] ABORT: missing attempt-3 stdout shard_${s}.out (cross-check input)" >&2
    exit 1
  fi
done

# Geometry must still hash to its launch-time record — protocol §3. The
# recorded value must LOOK like a sha256 (an empty record must not verify
# vacuously), and the same pin is exported to every shard so the process
# that LOADS the geometry re-checks it (fail-early, not 21h later).
if [ ! -f "$OUT_DIR/geometry.sha256" ]; then
  echo "[replay] ABORT: no launch-time geometry.sha256 record in $OUT_DIR" >&2
  exit 1
fi
rec=$(awk '{print $1}' "$OUT_DIR/geometry.sha256")
if ! printf '%s' "$rec" | grep -Eq '^[0-9a-f]{64}$'; then
  echo "[replay] ABORT: geometry.sha256 record is not a sha256: '$rec'" >&2
  exit 1
fi
cur=$(sha256sum "$OUT_DIR/rsi_geometry.npz" | awk '{print $1}')
if [ "$rec" != "$cur" ]; then
  echo "[replay] ABORT: geometry hash drifted ($cur != recorded $rec) — bit-identity impossible" >&2
  exit 1
fi

# mkdir BEFORE the pre-existing-pickle scan, not after. `find` on a MISSING
# directory exits 1; `2>/dev/null` hides the message but `pipefail` still
# propagates the status into the assignment, so `set -e` killed the driver here
# — silently, because the only output was suppressed. The header warns about
# the empty-GLOB form of this trap and the switch to `find` dodged that one;
# the missing-DIRECTORY form was still live, and it aborted every replay launch
# before the first shard started (2026-08-17).
#
# Creating the directory first cannot weaken the check: a freshly created
# directory has no pickles in it, so the guard still only fires on a genuine
# leftover from an earlier replay.
mkdir -p "$REPLAY_DIR"
existing=$(find "$REPLAY_DIR" -maxdepth 1 -name 'rsi_canary_null_*.pkl' | wc -l)
if [ "$existing" -gt 0 ]; then
  echo "[replay] ABORT: $existing pre-existing pickle(s) in $REPLAY_DIR — move aside deliberately" >&2
  exit 1
fi

set -a
if ! source /etc/sibyl/env; then
  echo "[replay] ABORT: /etc/sibyl/env failed to source" >&2
  exit 1
fi
set +a

echo "[replay] launching $N_SHARDS shards ($REPS_TOTAL reps, geometry ${rec:0:12}…) at $(date -Is)"
pids=()
for s in $(seq 0 $((N_SHARDS - 1))); do
  RSI_RUN3_OUT_DIR="$REPLAY_DIR" RSI_RUN3_EXPECT_GEOMETRY_SHA="$rec" \
    nice -n 10 "$PY" scripts/rsi_canary_null_shard.py "$s" "$N_SHARDS" "$REPS_TOTAL" \
    > "$REPLAY_DIR/shard_${s}.out" 2>&1 &
  pids+=($!)
done

rc_total=0
failed=""
for i in "${!pids[@]}"; do
  rc=0
  wait "${pids[$i]}" || rc=$?
  echo "[replay] shard $i exited rc=$rc"
  if [ "$rc" -ne 0 ]; then rc_total=1; failed="$failed $i"; fi
done

produced=$(find "$REPLAY_DIR" -maxdepth 1 -name 'rsi_canary_null_*.result.pkl' 2>/dev/null | wc -l)
echo "[replay] complete at $(date -Is); result pickles: $produced/$N_SHARDS"
grep -h "CANARY-NULL SHARD" "$REPLAY_DIR"/shard_*.out 2>/dev/null || true
if [ "$produced" -ne "$N_SHARDS" ]; then
  echo "[replay] INCOMPLETE — failed shard(s):${failed:- none-but-results-missing}" >&2
  echo "[replay] rerun each deterministically: RSI_RUN3_OUT_DIR=$REPLAY_DIR RSI_RUN3_EXPECT_GEOMETRY_SHA=$rec $PY scripts/rsi_canary_null_shard.py <shard> $N_SHARDS $REPS_TOTAL" >&2
  exit 1
fi
echo "[replay] next: $PY scripts/rsi_pool_verdict.py $REPLAY_DIR --verify-against $OUT_DIR"
exit "$rc_total"

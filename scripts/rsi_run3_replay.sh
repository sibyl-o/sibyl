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

# Preconditions: attempt 3 must be COMPLETE (all 12 artifacts) and the
# geometry must still hash to its launch-time record — protocol §3.
originals=$(ls "$OUT_DIR"/rsi_canary_null_*.artifact.pkl 2>/dev/null | wc -l)
if [ "$originals" -ne "$N_SHARDS" ]; then
  echo "[replay] ABORT: attempt 3 incomplete ($originals/$N_SHARDS artifacts) — replay only after completion" >&2
  exit 1
fi
if [ ! -f "$OUT_DIR/geometry.sha256" ]; then
  echo "[replay] ABORT: no launch-time geometry.sha256 record in $OUT_DIR" >&2
  exit 1
fi
if ! (cd "$(dirname "$OUT_DIR/geometry.sha256")" && sha256sum -c <(awk '{print $1"  rsi_geometry.npz"}' geometry.sha256) >/dev/null 2>&1); then
  # portable fallback: compare recomputed hash to the recorded one
  rec=$(awk '{print $1}' "$OUT_DIR/geometry.sha256")
  cur=$(sha256sum "$OUT_DIR/rsi_geometry.npz" | awk '{print $1}')
  if [ "$rec" != "$cur" ]; then
    echo "[replay] ABORT: geometry hash drifted ($cur != recorded $rec) — bit-identity impossible" >&2
    exit 1
  fi
fi
existing=$(ls "$REPLAY_DIR"/rsi_canary_null_*.pkl 2>/dev/null | wc -l)
if [ "$existing" -gt 0 ]; then
  echo "[replay] ABORT: $existing pre-existing pickle(s) in $REPLAY_DIR — move aside deliberately" >&2
  exit 1
fi
mkdir -p "$REPLAY_DIR"

set -a
if ! source /etc/sibyl/env; then
  echo "[replay] ABORT: /etc/sibyl/env failed to source" >&2
  exit 1
fi
set +a

echo "[replay] launching $N_SHARDS shards ($REPS_TOTAL reps, geometry $(awk '{print substr($1,1,12)}' "$OUT_DIR/geometry.sha256")…) at $(date -Is)"
pids=()
for s in $(seq 0 $((N_SHARDS - 1))); do
  RSI_RUN3_OUT_DIR="$REPLAY_DIR" nice -n 10 "$PY" scripts/rsi_canary_null_shard.py "$s" "$N_SHARDS" "$REPS_TOTAL" \
    > "$REPLAY_DIR/shard_${s}.out" 2>&1 &
  pids+=($!)
done

rc_total=0
failed=""
for i in "${!pids[@]}"; do
  wait "${pids[$i]}"; rc=$?
  echo "[replay] shard $i exited rc=$rc"
  if [ "$rc" -ne 0 ]; then rc_total=1; failed="$failed $i"; fi
done

produced=$(ls "$REPLAY_DIR"/rsi_canary_null_*.result.pkl 2>/dev/null | wc -l)
echo "[replay] complete at $(date -Is); result pickles: $produced/$N_SHARDS"
grep -h "CANARY-NULL SHARD" "$REPLAY_DIR"/shard_*.out 2>/dev/null || true
if [ "$produced" -ne "$N_SHARDS" ]; then
  echo "[replay] INCOMPLETE — failed shard(s):${failed:- none-but-results-missing}" >&2
  echo "[replay] rerun each deterministically: RSI_RUN3_OUT_DIR=$REPLAY_DIR $PY scripts/rsi_canary_null_shard.py <shard> $N_SHARDS $REPS_TOTAL" >&2
  exit 1
fi
echo "[replay] next: $PY scripts/rsi_pool_verdict.py $REPLAY_DIR --verify-against $OUT_DIR"
exit "$rc_total"

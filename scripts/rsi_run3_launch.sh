#!/bin/bash
# Run-3 canary-matched null launcher (A5-5.2 — launch only AFTER the sweep
# commit that carries this script). Builds the geometry if absent, launches
# N_SHARDS shards in parallel at low priority, waits, prints the tally.
#
# Run under a transient systemd unit so it survives ssh disconnects:
#   systemd-run --user --unit=sibyl-rsi-run3 \
#     --property=WorkingDirectory=/home/sibyl/sibyl \
#     bash scripts/rsi_run3_launch.sh
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

N_SHARDS="${RSI_RUN3_SHARDS:-12}"
REPS_TOTAL="${RSI_RUN3_REPS:-200}"
PY=".venv/bin/python"
OUT_DIR="data/research/rsi_run3"
mkdir -p "$OUT_DIR"

if [ ! -f "$OUT_DIR/rsi_geometry.npz" ]; then
  echo "[run3] building geometry -> $OUT_DIR/rsi_geometry.npz"
  set -a; source /etc/sibyl/env 2>/dev/null; set +a
  "$PY" scripts/rsi_build_geometry.py "$OUT_DIR/rsi_geometry.npz" || exit 1
fi
sha256sum "$OUT_DIR/rsi_geometry.npz" | tee "$OUT_DIR/geometry.sha256"

echo "[run3] launching $N_SHARDS shards ($REPS_TOTAL reps total) at $(date -Is)"
pids=()
for s in $(seq 0 $((N_SHARDS - 1))); do
  nice -n 10 "$PY" scripts/rsi_canary_null_shard.py "$s" "$N_SHARDS" "$REPS_TOTAL" \
    > "$OUT_DIR/shard_${s}.out" 2>&1 &
  pids+=($!)
done

rc_total=0
for i in "${!pids[@]}"; do
  wait "${pids[$i]}"; rc=$?
  echo "[run3] shard $i exited rc=$rc"
  [ "$rc" -ne 0 ] && rc_total=1
done

echo "[run3] complete at $(date -Is); artifacts:"
ls -la "$OUT_DIR"/rsi_canary_null_*.artifact.pkl 2>/dev/null
grep -h "CANARY-NULL SHARD" "$OUT_DIR"/shard_*.out 2>/dev/null
exit "$rc_total"

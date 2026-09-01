#!/bin/bash
# Run-3 canary-matched null launcher (A5-5.2 — launch only AFTER the sweep
# commit that carries this script). Hardened per the #1796 panel:
#   - single-instance flock (double-launch TOCTOU)
#   - geometry ALWAYS rebuilt fresh (the sweep doc's §10 contract; a stale
#     npz is refused rather than silently reused)
#   - pre-existing shard artifacts REFUSE the launch (stale-generation
#     contamination; move them aside deliberately, never auto-clobbered)
#   - preflight failures abort before any shard spawns
#   - exit 0 requires artifact count == N_SHARDS
# Failed shards are DETERMINISTICALLY RERUNNABLE: machinery seeds derive
# from (base_seed, world, rep) — rerunning a crashed shard reproduces it
# bit-identically, so a crash is recoverable without voiding the run.
#
# Run under a transient systemd unit so it survives ssh disconnects
# (requires loginctl lingering for the user — verify before launch):
#   sibyl: no-exit-contract (shard orchestrator, exits 0/1 only — the DETECTOR
#   is rsi_run_canary.py, launched separately)
#   systemd-run --user --unit=sibyl-rsi-run3 \
#     --property=WorkingDirectory=/home/sibyl/sibyl \
#     bash scripts/rsi_run3_launch.sh
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

N_SHARDS="${RSI_RUN3_SHARDS:-12}"
REPS_TOTAL="${RSI_RUN3_REPS:-200}"
PY=".venv/bin/python"
OUT_DIR="data/research/rsi_run3"
LOCK="$OUT_DIR/.launch.lock"
mkdir -p "$OUT_DIR"

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[run3] ABORT: another launch holds $LOCK" >&2
  exit 1
fi

existing=$(ls "$OUT_DIR"/rsi_canary_null_*.artifact.pkl 2>/dev/null | wc -l)
if [ "$existing" -gt 0 ]; then
  echo "[run3] ABORT: $existing pre-existing artifact(s) in $OUT_DIR —" >&2
  echo "        move them aside deliberately before relaunching." >&2
  exit 1
fi

# Geometry: ALWAYS fresh (sweep §10). A failed env source or build aborts.
rm -f "$OUT_DIR/rsi_geometry.npz"
echo "[run3] building geometry -> $OUT_DIR/rsi_geometry.npz"
set -a
if ! source /etc/sibyl/env; then
  echo "[run3] ABORT: /etc/sibyl/env failed to source" >&2
  exit 1
fi
set +a
if ! "$PY" scripts/rsi_build_geometry.py "$OUT_DIR/rsi_geometry.npz"; then
  echo "[run3] ABORT: geometry build failed" >&2
  exit 1
fi
if ! sha256sum "$OUT_DIR/rsi_geometry.npz" | tee "$OUT_DIR/geometry.sha256"; then
  echo "[run3] ABORT: geometry sha256 failed" >&2
  exit 1
fi

echo "[run3] launching $N_SHARDS shards ($REPS_TOTAL reps total) at $(date -Is)"
pids=()
for s in $(seq 0 $((N_SHARDS - 1))); do
  nice -n 10 "$PY" scripts/rsi_canary_null_shard.py "$s" "$N_SHARDS" "$REPS_TOTAL" \
    > "$OUT_DIR/shard_${s}.out" 2>&1 &
  pids+=($!)
done

rc_total=0
failed=""
for i in "${!pids[@]}"; do
  wait "${pids[$i]}"; rc=$?
  echo "[run3] shard $i exited rc=$rc"
  if [ "$rc" -ne 0 ]; then rc_total=1; failed="$failed $i"; fi
done

produced=$(ls "$OUT_DIR"/rsi_canary_null_*.artifact.pkl 2>/dev/null | wc -l)
echo "[run3] complete at $(date -Is); artifacts: $produced/$N_SHARDS"
grep -h "CANARY-NULL SHARD" "$OUT_DIR"/shard_*.out 2>/dev/null
if [ "$produced" -ne "$N_SHARDS" ]; then
  echo "[run3] INCOMPLETE — failed shard(s):${failed:- none-but-artifacts-missing}" >&2
  echo "[run3] rerun each failed shard (deterministic):" >&2
  echo "        $PY scripts/rsi_canary_null_shard.py <shard> $N_SHARDS $REPS_TOTAL" >&2
  exit 1
fi
exit "$rc_total"

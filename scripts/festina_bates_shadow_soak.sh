#!/usr/bin/env bash
# Bates stress_headroom shadow-soak driver.
#
# Runs nightly AFTER the Festina production cycle has finished
# consuming the proxy stress_headroom.json. Re-runs the OCaml
# festina-write with --enable-bates so the *real* Bates Monte Carlo
# tail value gets computed against today's surface, snapshots both the
# proxy and bates outputs to a dated archive, then restores the proxy
# so production keeps using the documented sign-honest proxy until the
# operator decides to flip it on permanently.
#
# Soak window: one week minimum. Compare the dated proxy/bates JSON
# pairs in /tmp/sibyl-dx/shadow/ for sign agreement and plausible
# magnitudes before flipping --enable-bates into the production
# sibyl-dx-festina-writer.service ExecStart.
#
# Timing (America/New_York):
#   21:45  realized_tail_service writes baseline (sibyl-realized-tail-writer)
#   22:00  realized_variance writes (sibyl-realized-variance-writer)
#   22:15  festina-write (default, proxy)            — production cycle
#   22:30  Python consumer reads /tmp/sibyl-dx/stress_headroom.json
#   23:00  THIS SCRIPT — bates rerun + archive + restore
#
# Safety:
#   - Snapshots the production proxy BEFORE overwriting it.
#   - Restores the proxy on exit (set -e + trap). If the script crashes
#     after the bates rewrite but before restore, the next 22:15 cycle
#     regenerates the proxy file anyway — 23h of drift in the worst
#     case, well within the soak's tolerance.
#   - Idempotent in archive: ${IPC_BASE_DIR}/shadow/YYYY-MM-DD/{proxy,bates}.json

set -euo pipefail

IPC_DIR="${IPC_BASE_DIR:-/tmp/sibyl-dx}"
PROXY="${IPC_DIR}/stress_headroom.json"
SHADOW_ROOT="${IPC_DIR}/shadow"
TODAY="$(date -u +%Y-%m-%d)"
ARCHIVE="${SHADOW_ROOT}/${TODAY}"
SIBYL_DX="${SIBYL_DX_BIN:-/home/sibyl/sibyl/ocaml/_build/install/default/bin/sibyl-dx}"

mkdir -p "${ARCHIVE}"

if [[ ! -f "${PROXY}" ]]; then
    echo "shadow-soak: no proxy stress_headroom.json at ${PROXY} — production cycle hasn't run yet" >&2
    exit 1
fi

# Snapshot the proxy
cp "${PROXY}" "${ARCHIVE}/proxy.json"

# Restore the proxy on any exit path (including SIGTERM during the
# bates rerun)
trap 'cp "${ARCHIVE}/proxy.json" "${PROXY}" 2>/dev/null || true' EXIT

# Run festina-write with --enable-bates against the same IPC dir.
# Reads existing options_chain / spot_prices / realized_tail; writes
# all three Festina artifacts but only stress_headroom.json picks up
# the Bates code path.
"${SIBYL_DX}" festina-write \
    -ipc-base "${IPC_DIR}" \
    -enable-bates \
    > "${ARCHIVE}/bates_run.log" 2>&1 \
    || {
        echo "shadow-soak: festina-write -enable-bates failed (see ${ARCHIVE}/bates_run.log)" >&2
        exit 2
    }

# Snapshot the bates output (still in /tmp/sibyl-dx/stress_headroom.json)
cp "${PROXY}" "${ARCHIVE}/bates.json"

# Compute a quick diff summary to journal: how many tickers agree on
# sign, mean absolute deviation in tail_headroom, top 5 disagreements
python3 - "${ARCHIVE}/proxy.json" "${ARCHIVE}/bates.json" <<'PY'
import json, sys

proxy = json.load(open(sys.argv[1]))["scores"]
bates = json.load(open(sys.argv[2]))["scores"]
common = sorted(set(proxy) & set(bates))
if not common:
    print(f"shadow-soak: no overlap (proxy={len(proxy)} bates={len(bates)})")
    sys.exit(0)

agreed = 0
deltas = []
for t in common:
    p = proxy[t]["tail_headroom"]
    b = bates[t]["tail_headroom"]
    if (p < 0) == (b < 0):
        agreed += 1
    deltas.append((t, b - p, p, b))

deltas.sort(key=lambda x: abs(x[1]), reverse=True)
mad = sum(abs(d[1]) for d in deltas) / len(deltas)
pct = 100.0 * agreed / len(common)
print(
    f"shadow-soak: tickers={len(common)} sign_agree={agreed}/{len(common)} ({pct:.0f}%) "
    f"mean_abs_diff={mad:.4f}"
)
print("top-5 disagreements (ticker | bates - proxy | proxy | bates):")
for t, d, p, b in deltas[:5]:
    print(f"  {t:6s}  {d:+.4f}  {p:+.4f}  {b:+.4f}")
PY

# Restore happens via the EXIT trap

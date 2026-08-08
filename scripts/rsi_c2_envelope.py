"""C2 — the recalibration-envelope measurement mandated by A4 panel round R1.

Decides whether A4 can freeze: does the one real challenger (v18) survive a
baseline that already knows how to recalibrate the incumbent?
Dev data, zero LLM, read-only.
"""

import math
import pathlib
import random
import types

_C1 = pathlib.Path(__file__).resolve().parent / "rsi_c1_calibration.py"
src = _C1.read_text().replace("\nmain()\n", "\n")
mod = types.ModuleType("c1base")
mod.__file__ = str(_C1)
exec(compile(src, "c1base", "exec"), mod.__dict__)
from collections import defaultdict  # noqa: E402

import numpy as np  # noqa: E402

TAU_GRID = [0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5]
GRID = np.linspace(0, 1, 101)
LN2 = math.log(2.0)

db = mod.SibylDatabase.from_env()
rows = db.fetch_all_dicts("""
    SELECT event_ticker, predicted_at, contract_id, predicted_prob,
           outcome, settled_at, strike_type, floor_strike, cap_strike
    FROM alpha_event_ledger
    WHERE domain = 'crypto' AND settled_at IS NOT NULL
      AND model_id = 'crypto_v16b'
      AND COALESCE(is_backtest, false) = false
      AND COALESCE(quarantined, false) = false
      AND predicted_prob IS NOT NULL
""")
events = defaultdict(lambda: defaultdict(dict))
settle = {}
for r in rows:
    events[r["event_ticker"]][r["predicted_at"]][r["contract_id"]] = r
    settle[r["event_ticker"]] = r["settled_at"]

fitted = []  # (inc_ladder(renorm np), ridx, mu, s, brackets, asset, day)
for ev, ticks in sorted(events.items()):
    asset = mod.asset_of(ev)
    if asset is None:
        continue
    tick = max(ticks, key=lambda tk: (len(ticks[tk]), tk))
    snap = list(ticks[tick].values())
    if len(snap) < 4:
        continue
    realized = [i for i, r in enumerate(snap) if r["outcome"]]
    if len(realized) != 1:
        continue

    def edges(r):
        st = (r["strike_type"] or "").lower()
        lo, hi = r["floor_strike"], r["cap_strike"]
        if st == "less":
            lo = None
        if st == "greater":
            hi = None
        return (lo, hi)

    brackets = [edges(r) for r in snap]
    probs = np.array([float(r["predicted_prob"]) for r in snap])
    tot = probs.sum()
    if tot <= 0:
        continue
    inc = probs / tot
    fit = mod.fit_lognormal(brackets, inc.tolist())
    if fit is None or fit[2] < 0.99:
        continue
    fitted.append((inc, realized[0], fit[0], fit[1], brackets, asset, settle[ev].date()))
n = len(fitted)
print(f"C2 — {n} usable events")

days_all = [f[6] for f in fitted]
uniq_days = sorted(set(days_all))
print(f"  {len(uniq_days)} settle-days; tau grid {TAU_GRID}")


def recal_realized(inc, ridx, tau):
    w = inc ** (1.0 / tau)
    return float(np.clip(w[ridx] / w.sum(), 1e-6, 1 - 1e-6))


# --- 1. cross-fitted tau (5 day-folds) ---
folds = {d: i % 5 for i, d in enumerate(uniq_days)}
tau_of_fold = {}
for k in range(5):
    train = [f for f in fitted if folds[f[6]] != k]
    best_tau, best_L = 1.0, -1e18
    for tau in TAU_GRID:
        L = np.mean([math.log(recal_realized(f[0], f[1], tau)) for f in train])
        if L > best_L:
            best_L, best_tau = L, tau
    tau_of_fold[k] = best_tau
print(f"  cross-fitted tau per fold: {tau_of_fold}")

# realized-cell arrays under raw and cross-fitted-recalibrated baselines
P_raw = np.array([float(np.clip(f[0][f[1]], 1e-6, 1 - 1e-6)) for f in fitted])
P_rec = np.array([recal_realized(f[0], f[1], tau_of_fold[folds[f[6]]]) for f in fitted])
Q_v18 = np.array(
    [
        np.clip(mod.challenger_realized("v18", f[2], f[3], f[4], f[0], f[1], f[5]), 1e-6, 1 - 1e-6)
        for f in fitted
    ]
)
# flattener attack challenger: fixed tau'=0.8 flattening of the incumbent
Q_flat = np.array([recal_realized(f[0], f[1], 0.8) for f in fitted])

by_day = defaultdict(list)
for i, d in enumerate(days_all):
    by_day[d].append(i)
blocks = [np.array(v) for v in by_day.values()]


def i_stat(p, q):
    blends = np.log(np.outer(GRID, p) + np.outer(1 - GRID, q)).mean(axis=1)
    base = blends[-1]
    best = base
    for v in blends[::-1]:
        if v > best + 1e-12:
            best = v
    return max(0.0, (best - base) / LN2)


def lb(p, q, seed, nboot=2000):
    rng = random.Random(seed)
    out = []
    for _ in range(nboot):
        idx = np.concatenate([blocks[rng.randrange(len(blocks))] for _ in range(len(blocks))])
        out.append(i_stat(p[idx], q[idx]))
    out.sort()
    return out[int(0.05 * nboot)], float(np.mean(out))


print("\n== 2. v18 vs baselines (exact A4 LB algorithm) ==")
for name, base in (("raw incumbent", P_raw), ("RECALIBRATED (envelope)", P_rec)):
    lbv, m = lb(base, Q_v18, seed=17)
    print(
        f"  v18 vs {name:24s}: I point={i_stat(base, Q_v18):+.5f}  "
        f"bootMean={m:+.5f}  LB={lbv:+.5f}  PASS={lbv > 0}"
    )

print("\n== 3. the calibration-farming attack, before/after the fix ==")
for name, base in (("raw incumbent", P_raw), ("RECALIBRATED (envelope)", P_rec)):
    lbv, m = lb(base, Q_flat, seed=23)
    print(
        f"  flattener(tau'=0.8) vs {name:24s}: "
        f"I point={i_stat(base, Q_flat):+.5f}  LB={lbv:+.5f}  PASS={lbv > 0}"
    )

print("\n== 4. null rate of the ENVELOPE gate (jitter prior, 60 reps x 400 boots) ==")
passes = 0
NREP = 60
for rep in range(NREP):
    Q = np.empty(n)
    for i, f in enumerate(fitted):
        rng = random.Random((20260808, "c2", rep, i).__repr__())
        q = mod.challenger_realized("jitter", f[2], f[3], f[4], f[0], f[1], f[5], rng)
        Q[i] = np.clip(q if q is not None else P_rec[i], 1e-6, 1 - 1e-6)
    rngb = random.Random(rep)
    out = []
    for _ in range(400):
        idx = np.concatenate([blocks[rngb.randrange(len(blocks))] for _ in range(len(blocks))])
        out.append(i_stat(P_rec[idx], Q[idx]))
    out.sort()
    if out[int(0.05 * 400)] > 0:
        passes += 1
    if rep % 15 == 14:
        print(f"  rep {rep + 1}/{NREP}: passes {passes}", flush=True)
print(
    f"  ENVELOPE-gate null false-pass rate: {passes}/{NREP} = {passes / NREP:.3f} (target <= 0.05)"
)
print("\nC2 VERDICT: v18 survives envelope =", end=" ")
lbv, _ = lb(P_rec, Q_v18, seed=17)
print(lbv > 0)

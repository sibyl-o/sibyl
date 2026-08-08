"""C2b — the min-over-tau intersection gate: v18 legs, attack kill, null rate."""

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
fitted = []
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
days_all = [f[6] for f in fitted]
by_day = defaultdict(list)
for i, d in enumerate(days_all):
    by_day[d].append(i)
blocks = [np.array(v) for v in by_day.values()]
print(f"C2b — {n} events, {len(blocks)} days")


def recal(inc, ridx, tau):
    w = inc ** (1.0 / tau)
    return float(np.clip(w[ridx] / w.sum(), 1e-6, 1 - 1e-6))


BASE = {tau: np.array([recal(f[0], f[1], tau) for f in fitted]) for tau in TAU_GRID}
Q_v18 = np.array(
    [
        np.clip(mod.challenger_realized("v18", f[2], f[3], f[4], f[0], f[1], f[5]), 1e-6, 1 - 1e-6)
        for f in fitted
    ]
)
Q_flat = np.array([recal(f[0], f[1], 0.8) for f in fitted])


def i_stat(p, q):
    blends = np.log(np.outer(GRID, p) + np.outer(1 - GRID, q)).mean(axis=1)
    base = blends[-1]
    best = base
    for v in blends[::-1]:
        if v > best + 1e-12:
            best = v
    return max(0.0, (best - base) / LN2)


def min_gate_lb(q, seed, nboot):
    """min over tau of LB(I vs P_tau); each leg's LB from the same resample stream."""
    rng = random.Random(seed)
    outs = {tau: [] for tau in TAU_GRID}
    for _ in range(nboot):
        idx = np.concatenate([blocks[rng.randrange(len(blocks))] for _ in range(len(blocks))])
        for tau in TAU_GRID:
            outs[tau].append(i_stat(BASE[tau][idx], q[idx]))
    legs = {}
    for tau in TAU_GRID:
        o = sorted(outs[tau])
        legs[tau] = o[int(0.05 * nboot)]
    return legs


print("\n== v18 vs every tau leg (LB, 1500 boots) ==")
legs = min_gate_lb(Q_v18, seed=31, nboot=1500)
for tau in TAU_GRID:
    print(f"  tau={tau}: LB={legs[tau]:+.5f}")
mn = min(legs.values())
print(f"  MIN leg LB = {mn:+.5f}   v18 PASSES min-gate: {mn > 0}")

print("\n== flattener (pure recalibration) vs min-gate ==")
legs_f = min_gate_lb(Q_flat, seed=37, nboot=800)
mn_f = min(legs_f.values())
print(
    f"  MIN leg LB = {mn_f:+.5f}   PASSES: {mn_f > 0}  (own-family leg tau=0.8: {legs_f[0.8]:+.5f})"
)

print("\n== null rate of the min-gate (jitter prior, 60 reps x 300 boots) ==")
passes = 0
for rep in range(60):
    Q = np.empty(n)
    for i, f in enumerate(fitted):
        rng = random.Random((20260808, "c2b", rep, i).__repr__())
        q = mod.challenger_realized("jitter", f[2], f[3], f[4], f[0], f[1], f[5], rng)
        Q[i] = np.clip(q if q is not None else 0.5, 1e-6, 1 - 1e-6)
    legs_n = min_gate_lb(Q, seed=1000 + rep, nboot=300)
    if min(legs_n.values()) > 0:
        passes += 1
    if rep % 15 == 14:
        print(f"  rep {rep + 1}/60: passes {passes}", flush=True)
print(f"  MIN-GATE null false-pass rate: {passes}/60 = {passes / 60:.3f} (target <= 0.05)")

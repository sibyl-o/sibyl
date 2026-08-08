"""The A4 freeze gate — 11-leg intersection, as measured by C3/C3b.

Normative reproduction for pre-registration §12 (A4, frozen at merge of PR
#1767). Legs: nine frozen temperatures {0.7..1.5}, the global outcome-free
tau* projection, and the per-day tau*_d projection composite. B=2,000, one
shared resample stream, min-of-per-leg-LBs, sorted[int(0.05*B)], strict > 0.

Run on gmk (dev data, read-only), sharded:
    .venv/bin/python scripts/rsi_c3_freeze_gate.py <shard 0..4> 5
Shard 0 = v18 + deterministic challengers; shards 1-4 = null families.
Companion instruments: rsi_c1_calibration.py (loaded as a module for the
fit/challenger machinery), rsi_c1_rps.py, rsi_c2_envelope.py, rsi_c2b_min_gate.py.
"""

import math
import pathlib
import random
import sys
import types

_C1 = pathlib.Path(__file__).resolve().parent / "rsi_c1_calibration.py"
src = _C1.read_text().replace("\nmain()\n", "\n")
mod = types.ModuleType("c1base")
mod.__file__ = str(_C1)
exec(compile(src, "c1base", "exec"), mod.__dict__)
from collections import defaultdict  # noqa: E402

import numpy as np  # noqa: E402
from scipy.optimize import minimize_scalar  # noqa: E402

SHARD = int(sys.argv[1]) if len(sys.argv) > 1 else 0
NSHARD = int(sys.argv[2]) if len(sys.argv) > 2 else 1
B_GATE = 2000
TAU_GRID = [0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5]
GRID = np.linspace(0, 1, 101)
LN2 = math.log(2.0)

db = mod.SibylDatabase.from_env()
rows = db.fetch_all_dicts("""
    SELECT event_ticker, predicted_at, contract_id, predicted_prob,
           outcome, settled_at, strike_type, floor_strike, cap_strike
    FROM alpha_event_ledger
    WHERE domain='crypto' AND settled_at IS NOT NULL AND model_id='crypto_v16b'
      AND COALESCE(is_backtest,false)=false AND COALESCE(quarantined,false)=false
      AND predicted_prob IS NOT NULL""")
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
        return (
            None if st == "less" else r["floor_strike"],
            None if st == "greater" else r["cap_strike"],
        )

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


def recal_ladder(inc, tau):
    w = inc ** (1.0 / tau)
    return w / w.sum()


def realized_of(lad, ridx):
    return float(np.clip(lad[ridx], 1e-6, 1 - 1e-6))


INC_LADDERS = [f[0] for f in fitted]
RIDX = [f[1] for f in fitted]
BASE = {
    t: np.array([realized_of(recal_ladder(INC_LADDERS[i], t), RIDX[i]) for i in range(n)])
    for t in TAU_GRID
}


def tau_star(chal_ladders):
    """Outcome-free projection: argmin_tau mean full-ladder L2 to the challenger."""

    def d(tau):
        return float(
            np.mean(
                [
                    np.sum((recal_ladder(INC_LADDERS[i], tau) - chal_ladders[i]) ** 2)
                    for i in range(n)
                ]
            )
        )

    res = minimize_scalar(d, bounds=(0.5, 2.0), method="bounded", options={"xatol": 1e-3})
    return float(res.x)


def i_stat(p, q):
    blends = np.log(np.outer(GRID, p) + np.outer(1 - GRID, q)).mean(axis=1)
    base = blends[-1]
    best = base
    for v in blends[::-1]:
        if v > best + 1e-12:
            best = v
    return max(0.0, (best - base) / LN2)


def tau_star_day(chal_ladders):
    """Per-day outcome-free projection: for each settle-day, the tau minimizing
    that day's mean full-ladder L2 to the challenger. Closes the cluster-aligned
    day-heterogeneous recalibration family (C3 measured it at 7/100)."""
    taus = {}
    for d, idxs in by_day.items():

        def dd(tau, idxs=idxs):
            return float(
                np.mean(
                    [
                        np.sum((recal_ladder(INC_LADDERS[i], tau) - chal_ladders[i]) ** 2)
                        for i in idxs
                    ]
                )
            )

        taus[d] = float(
            minimize_scalar(dd, bounds=(0.5, 2.0), method="bounded", options={"xatol": 1e-3}).x
        )
    return taus


def ten_leg_gate(chal_ladders, q_realized, seed, nboot=B_GATE, verbose=False):
    ts = tau_star(chal_ladders)
    base_star = np.array([realized_of(recal_ladder(INC_LADDERS[i], ts), RIDX[i]) for i in range(n)])
    tsd = tau_star_day(chal_ladders)
    base_day = np.array(
        [realized_of(recal_ladder(INC_LADDERS[i], tsd[days_all[i]]), RIDX[i]) for i in range(n)]
    )
    legs_src = dict(BASE)
    legs_src["tau*"] = base_star
    legs_src["tau*_day"] = base_day
    rng = random.Random(seed)
    outs = {k: [] for k in legs_src}
    for _ in range(nboot):
        idx = np.concatenate([blocks[rng.randrange(len(blocks))] for _ in range(len(blocks))])
        for k, b in legs_src.items():
            outs[k].append(i_stat(b[idx], q_realized[idx]))
    legs = {k: sorted(v)[int(0.05 * nboot)] for k, v in outs.items()}
    if verbose:
        for k in list(TAU_GRID) + ["tau*", "tau*_day"]:
            zc = sum(1 for x in outs[k] if x == 0.0)
            print(f"    leg {k}: LB={legs[k]:+.5f}  zero-count={zc}/{nboot}", flush=True)
        print(f"    tau* = {ts:.3f}", flush=True)
    return min(legs.values()), ts


if SHARD == 0:
    print(f"C3 — {n} events / {len(blocks)} days; B_GATE={B_GATE}")
    print("== v18 through the 10-leg gate (B=2000) ==", flush=True)
    V18_LADDERS = []
    for f in fitted:
        c, nu = mod.V18[f[5]]["c"], mod.V18[f[5]]["nu"]
        lo_e, hi_e = mod._log_edges(f[4])
        from scipy.stats import t as st_t

        raw = np.clip(
            st_t.cdf((hi_e - f[2]) / (c * f[3]), df=nu)
            - st_t.cdf((lo_e - f[2]) / (c * f[3]), df=nu),
            0,
            None,
        )
        V18_LADDERS.append(raw / raw.sum())
    Q_v18 = np.array([realized_of(V18_LADDERS[i], RIDX[i]) for i in range(n)])
    mn, ts = ten_leg_gate(V18_LADDERS, Q_v18, seed=41, verbose=True)
    print(f"  v18 10-leg MIN = {mn:+.5f}  PASSES: {mn > 0}", flush=True)
    # mid-grid pure recals as named challengers (deterministic, one each)
    print("== mid-grid pure recalibrations through the 10-leg gate ==", flush=True)
    for tp in (0.75, 0.85, 0.95, 1.05, 1.25):
        CL = [recal_ladder(INC_LADDERS[i], tp) for i in range(n)]
        Q = np.array([realized_of(CL[i], RIDX[i]) for i in range(n)])
        mn, ts = ten_leg_gate(CL, Q, seed=43)
        print(f"  tau'={tp}: MIN leg = {mn:+.5f}  PASSES: {mn > 0}  (tau*={ts:.3f})", flush=True)
    # C2 envelope-as-challenger: per-fold cross-fitted taus from C2
    print("== C2 cross-fitted envelope as challenger ==", flush=True)
    uniq_days = sorted(set(days_all))
    folds = {d: i % 5 for i, d in enumerate(uniq_days)}
    FOLD_TAU = {0: 0.9, 1: 0.9, 2: 0.8, 3: 0.8, 4: 0.8}
    CL = [recal_ladder(INC_LADDERS[i], FOLD_TAU[folds[days_all[i]]]) for i in range(n)]
    Q = np.array([realized_of(CL[i], RIDX[i]) for i in range(n)])
    mn, ts = ten_leg_gate(CL, Q, seed=47)
    print(f"  envelope: MIN leg = {mn:+.5f}  PASSES: {mn > 0}  (tau*={ts:.3f})", flush=True)
else:
    # null families, sharded: shard 1..4 each runs 25 reps of each stochastic family
    fams = ["day_het"]
    reps = range((SHARD - 1) * 25, SHARD * 25)
    passes = {f: 0 for f in fams}
    for rep in reps:
        for fam in fams:
            CL = []
            for i, f in enumerate(fitted):
                rng = random.Random((20260808, "c3", fam, rep, i).__repr__())
                if fam == "jitter":
                    lad = mod.challenger_ladder if hasattr(mod, "challenger_ladder") else None
                    # jitter over v18 family per the frozen prior
                    nu = math.exp(rng.uniform(math.log(2.5), math.log(30.0)))
                    cm = math.exp(rng.gauss(0.0, 0.25))
                    sh = rng.gauss(0.0, 0.25) * f[3]
                    from scipy.stats import t as st_t

                    lo_e, hi_e = mod._log_edges(f[4])
                    raw = np.clip(
                        st_t.cdf((hi_e - (f[2] + sh)) / (cm * f[3]), df=nu)
                        - st_t.cdf((lo_e - (f[2] + sh)) / (cm * f[3]), df=nu),
                        0,
                        None,
                    )
                    CL.append(raw / raw.sum() if raw.sum() > 0 else INC_LADDERS[i])
                elif fam == "dirichlet_mix":
                    w = np.array([rng.gammavariate(1.0, 1.0) for _ in TAU_GRID])
                    w /= w.sum()
                    lad = sum(wk * recal_ladder(INC_LADDERS[i], tk) for wk, tk in zip(w, TAU_GRID))
                    CL.append(lad)
                else:  # day_het: per-day tau ~ N(0.85, 0.1) clipped
                    rngd = random.Random((20260808, "c3day", fam, rep, str(days_all[i])).__repr__())
                    td = min(1.5, max(0.6, rngd.gauss(0.85, 0.1)))
                    CL.append(recal_ladder(INC_LADDERS[i], td))
            Q = np.array([realized_of(CL[i], RIDX[i]) for i in range(n)])
            mn, _ = ten_leg_gate(CL, Q, seed=10_000 + rep)
            if mn > 0:
                passes[fam] += 1
        print(f"shard {SHARD} rep {rep}: {passes}", flush=True)
    print(f"SHARD {SHARD} FINAL: {passes}", flush=True)

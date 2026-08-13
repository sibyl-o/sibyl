"""C1 — the calibration study mandated by pre-registration §11 A3-2.

DEVELOPMENT DATA, zero LLM calls, read-only against the ledger. Run on gmk:

    set -a; source /etc/sibyl/env; set +a
    .venv/bin/python scripts/rsi_c1_calibration.py

Outputs everything A3-2 obliges C1 to publish:
  * per-pair Delta distribution (deciles, tail mass) for the density PANEL
  * sigma_p per pair as a one-sided 90% UPPER confidence bound via DAY-BLOCK
    bootstrap (settle-date blocks, which keeps contemporaneous BTC/ETH events
    in the same block)
  * sigma_p under the pipeline null-generator's jitter prior (frozen below)
  * v18's STATIC FLOOR: mean I_inc AND D_inc with one-sided bootstrap CIs,
    lambda* re-searched inside every resample (A3-1)
  * n_min = ceil(((1.645 + 0.842) * sigma_p / delta_bits)^2), sigma_p = the
    MAX of the per-pair 90% upper bounds across the named panel
  * projected block wall-clock and total duration vs the 18-month rule

Panel construction (family-swap at matched implied parameters): production's
ladder is a pure lognormal with zero learned params, so each event snapshot's
incumbent probs are inverted to their implied (mu, s) by 2-parameter fit; a
challenger re-prices the SAME strikes under a swapped distribution:
  v18-analog        Student-t_nu((ln k - mu) / (c * s)), per-asset (c, nu)
                    from models/crypto_v18/params.json. v18's per-bar drift
                    `loc` is omitted: mu is implied from the incumbent, which
                    already fixes location; adding loc*24 (~0.002 in log
                    space) would double-count drift and is sub-noise anyway.
  scale2x           lognormal, s' = 2s
  tailflat          0.8 * incumbent_renorm + 0.2 * uniform-over-ladder
  meanshift         lognormal, mu' = mu + 0.25 s
Events are VOIDED on: <4 distinct brackets, != 1 realized bracket, failed or
poor inversion (R^2 < 0.99 on renormalized ladder probs), or degenerate
renormalization. Void counts are published.

Pipeline null-generator jitter prior — FROZEN HERE (the null replicates and
the canary's matched configuration must use exactly this):
  nu ~ exp(U(ln 2.5, ln 30));  scale mult ~ exp(N(0, 0.25));
  shift ~ N(0, 0.25) * s;  independent per event per replicate, seeded.
"""

import json
import math
import pathlib
import random
from collections import defaultdict

import numpy as np
from scipy.optimize import minimize
from scipy.stats import norm
from scipy.stats import t as student_t

from sibyl.db import SibylDatabase

LN2 = math.log(2.0)
DELTA_BITS = 0.005 / LN2  # 0.0072135 — delta_min in the unit sigma_p is measured in
CLIP = 1e-6
ACCRUAL_CEILING = 45.0  # events/day — hard ceiling per A3-2
H_BLOCKS = 12
N_BOOT = 2000
SEED = 20260808


def _v18_params() -> dict:
    """Resolve params like production does: env var first, then repo-relative
    (works both in-tree and when the script is copied to /tmp on gmk)."""
    import os

    for base in (
        os.environ.get("SIBYL_CRYPTO_V18_PARAMS_DIR"),
        pathlib.Path(__file__).resolve().parents[1] / "models/crypto_v18",
        pathlib.Path.cwd() / "models/crypto_v18",
    ):
        if base is None:
            continue
        f = pathlib.Path(base) / "params.json"
        if f.exists():
            return json.loads(f.read_text())["assets"]
    raise FileNotFoundError("models/crypto_v18/params.json not found via env, script dir, or cwd")


V18 = _v18_params()


def asset_of(event_ticker: str) -> str | None:
    if "BTC" in event_ticker:
        return "BTC"
    if "ETH" in event_ticker:
        return "ETH"
    return None


def _log_edges(brackets) -> tuple[np.ndarray, np.ndarray]:
    """Per-bracket (lo, hi) log-strike arrays with ±inf for open tails."""
    lo = np.array([math.log(b[0]) if b[0] is not None and b[0] > 0 else -np.inf for b in brackets])
    hi = np.array([math.log(b[1]) if b[1] is not None and b[1] > 0 else np.inf for b in brackets])
    return lo, hi


def ladder_probs(vcdf, lo: np.ndarray, hi: np.ndarray) -> np.ndarray:
    """All bracket probs in two vectorized cdf calls (the per-bracket scalar
    version made each Nelder-Mead iteration cost ~2k scipy calls and a full
    run 30+ minutes; this is the same math 20x faster)."""
    return np.clip(vcdf(hi) - vcdf(lo), 0.0, None)


def fit_lognormal(brackets, probs) -> tuple[float, float, float] | None:
    """Invert (mu, s) from renormalized incumbent ladder probs.

    brackets: list of (lo, hi) with None for open tails. Returns (mu, s, r2)
    or None on failure. Init from boundary regression where possible, then
    Nelder-Mead on renormalized-model-vs-observed squared error.
    """
    # init: cumulative boundary regression on interior strikes
    strikes, cums = [], []
    acc = 0.0
    for (lo, hi), p in zip(brackets, probs):
        acc += p
        if hi is not None and hi > 0 and 0.001 < acc < 0.999:
            strikes.append(math.log(hi))
            cums.append(acc)
    if len(strikes) >= 2:
        z = norm.ppf(cums)
        A = np.vstack([z, np.ones(len(z))]).T
        s0, mu0 = np.linalg.lstsq(A, np.array(strikes), rcond=None)[0]
        s0 = abs(float(s0)) or 0.01
        mu0 = float(mu0)
    else:
        return None

    obs = np.array(probs)
    lo_e, hi_e = _log_edges(brackets)

    def loss(theta):
        mu, ls = theta
        s = math.exp(ls)
        model = ladder_probs(lambda x: norm.cdf((x - mu) / s), lo_e, hi_e)
        tot = model.sum()
        if tot <= 0:
            return 1e9
        model = model / tot
        return float(((model - obs) ** 2).sum())

    res = minimize(
        loss,
        [mu0, math.log(s0)],
        method="Nelder-Mead",
        options={"maxiter": 400, "xatol": 1e-8, "fatol": 1e-12},
    )
    mu, s = float(res.x[0]), math.exp(float(res.x[1]))
    model = ladder_probs(lambda x: norm.cdf((x - mu) / s), lo_e, hi_e)
    tot = model.sum()
    if tot <= 0:
        return None
    model = model / tot
    ss_res = float(((model - obs) ** 2).sum())
    ss_tot = float(((obs - obs.mean()) ** 2).sum()) or 1e-12
    return mu, s, 1.0 - ss_res / ss_tot


def challenger_realized(kind, mu, s, brackets, inc_renorm, realized_idx, asset, rng=None):
    """Renormalized challenger prob on the realized bracket."""
    if kind == "tailflat":
        k = len(inc_renorm)
        return 0.8 * inc_renorm[realized_idx] + 0.2 / k
    if kind == "v18":
        c, nu = V18[asset]["c"], V18[asset]["nu"]

        def cdf(x):
            return student_t.cdf((x - mu) / (c * s), df=nu)
    elif kind == "scale2x":

        def cdf(x):
            return norm.cdf((x - mu) / (2.0 * s))
    elif kind == "meanshift":
        m2 = mu + 0.25 * s

        def cdf(x):
            return norm.cdf((x - m2) / s)
    elif kind == "jitter":
        nu = math.exp(rng.uniform(math.log(2.5), math.log(30.0)))
        cm = math.exp(rng.gauss(0.0, 0.25))
        sh = rng.gauss(0.0, 0.25) * s

        def cdf(x):
            return student_t.cdf((x - (mu + sh)) / (cm * s), df=nu)
    else:
        raise ValueError(kind)
    lo_e, hi_e = _log_edges(brackets)
    raw = ladder_probs(cdf, lo_e, hi_e)
    tot = raw.sum()
    if tot <= 0:
        return None
    return float(raw[realized_idx] / tot)


def day_boot_sd_ub(deltas, days, n_boot=N_BOOT, seed=1):
    """One-sided 90% upper confidence bound on sd via day-block bootstrap."""
    by_day = defaultdict(list)
    for d, day in zip(deltas, days):
        by_day[day].append(d)
    blocks = list(by_day.values())
    rng = random.Random(seed)
    sds = []
    for _ in range(n_boot):
        flat = [x for _ in range(len(blocks)) for x in blocks[rng.randrange(len(blocks))]]
        a = np.array(flat)
        if len(a) > 2:
            sds.append(float(a.std(ddof=1)))
    sds.sort()
    return sds[int(0.90 * len(sds))]


def i_inc_with_ci(p_inc, q_chal, days, n_boot=N_BOOT, seed=2):
    """Static floor: I_inc / D_inc point estimates + one-sided 95% bootstrap
    bounds, lambda* re-searched inside every resample (A3-1)."""
    p, q = np.array(p_inc), np.array(q_chal)
    grid = np.linspace(0.0, 1.0, 101)

    def stats(pp, qq):
        blends = np.log(np.outer(grid, pp) + np.outer(1.0 - grid, qq)).mean(axis=1)
        base = blends[-1]  # lambda = 1 -> pure incumbent
        # searched 1 -> 0, ties to lambda=1
        best = base
        for v in blends[::-1]:
            if v > best + 1e-12:
                best = v
        i_val = max(0.0, (best - base) / LN2)
        d_val = (np.log(qq).mean() - np.log(pp).mean()) / LN2
        return i_val, d_val

    i0, d0 = stats(p, q)
    by_day = defaultdict(list)
    for i, day in enumerate(days):
        by_day[day].append(i)
    blocks = list(by_day.values())
    rng = random.Random(seed)
    i_b, d_b = [], []
    for _ in range(n_boot):
        idx = [j for _ in range(len(blocks)) for j in blocks[rng.randrange(len(blocks))]]
        iv, dv = stats(p[idx], q[idx])
        i_b.append(iv)
        d_b.append(dv)
    i_b.sort()
    d_b.sort()
    lo5 = int(0.05 * n_boot)
    return i0, d0, i_b[lo5], d_b[lo5]


def main():
    db = SibylDatabase.from_env()
    rows = db.fetch_all_dicts(
        """
        SELECT event_ticker, predicted_at, contract_id, predicted_prob,
               outcome, settled_at, strike_type, floor_strike, cap_strike
        FROM alpha_event_ledger
        WHERE domain = 'crypto' AND settled_at IS NOT NULL
          AND model_id = 'crypto_v16b'
          AND COALESCE(is_backtest, false) = false
          AND COALESCE(quarantined, false) = false
          AND predicted_prob IS NOT NULL
        """
    )
    events = defaultdict(lambda: defaultdict(dict))
    settle = {}
    for r in rows:
        events[r["event_ticker"]][r["predicted_at"]][r["contract_id"]] = r
        settle[r["event_ticker"]] = r["settled_at"]

    panel = {k: {"deltas": [], "days": []} for k in ("v18", "scale2x", "tailflat", "meanshift")}
    jitter_reps = {i: {"deltas": [], "days": []} for i in range(5)}
    v18_pairs = {"p": [], "q": [], "days": []}
    voided = defaultdict(int)
    used_settles = []

    for ev, ticks in sorted(events.items()):
        asset = asset_of(ev)
        if asset is None:
            voided["no_asset"] += 1
            continue
        tick = max(ticks, key=lambda tk: (len(ticks[tk]), tk))
        snap = list(ticks[tick].values())
        if len(snap) < 4:
            voided["thin_ladder"] += 1
            continue
        realized = [i for i, r in enumerate(snap) if r["outcome"]]
        if len(realized) != 1:
            voided["no_realized"] += 1
            continue
        ridx = realized[0]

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
            voided["degenerate"] += 1
            continue
        inc_renorm = probs / tot

        fit = fit_lognormal(brackets, inc_renorm.tolist())
        if fit is None or fit[2] < 0.99:
            voided["bad_fit"] += 1
            continue
        mu, s, _ = fit
        p_real = float(np.clip(inc_renorm[ridx], CLIP, 1 - CLIP))
        day = settle[ev].date()
        used_settles.append(settle[ev])

        for kind in panel:
            q_real = challenger_realized(kind, mu, s, brackets, inc_renorm, ridx, asset)
            if q_real is None:
                continue
            q_real = float(np.clip(q_real, CLIP, 1 - CLIP))
            panel[kind]["deltas"].append((math.log(q_real) - math.log(p_real)) / LN2)
            panel[kind]["days"].append(day)
            if kind == "v18":
                v18_pairs["p"].append(p_real)
                v18_pairs["q"].append(q_real)
                v18_pairs["days"].append(day)
        for rep in jitter_reps:
            rng = random.Random((SEED, ev, rep).__repr__())
            q_real = challenger_realized("jitter", mu, s, brackets, inc_renorm, ridx, asset, rng)
            if q_real is None:
                continue
            q_real = float(np.clip(q_real, CLIP, 1 - CLIP))
            jitter_reps[rep]["deltas"].append((math.log(q_real) - math.log(p_real)) / LN2)
            jitter_reps[rep]["days"].append(day)

    n_events = len(used_settles)
    print(f"C1 CALIBRATION — {n_events} usable events   voided: {dict(voided)}")
    formal = n_events >= 1000
    if not formal:
        print(
            "  *** n < 1,000: A3-2's sample requirement is NOT met — results below are "
            "PRELIMINARY and the n_min/duration verdict is NOT the formal C1 output. "
            "Rerun once >= 1,000 usable events have settled. ***"
        )

    print("\n== per-pair Delta distributions (bits/event) + sigma_p 90% UB ==")
    sigma_ubs = {}
    for kind, d in panel.items():
        a = np.array(d["deltas"])
        dec = np.percentile(a, [10, 25, 50, 75, 90])
        tail = float((np.abs(a) > 2).mean())
        sd = float(a.std(ddof=1))
        ub = day_boot_sd_ub(d["deltas"], d["days"], seed=hash(kind) % 10_000)
        sigma_ubs[kind] = ub
        print(
            f"  {kind:9s} n={len(a)}  mean={a.mean():+.4f}  sd={sd:.4f}  "
            f"sigma_p 90%UB={ub:.4f}  deciles(10/25/50/75/90)="
            f"[{dec[0]:+.3f},{dec[1]:+.3f},{dec[2]:+.3f},{dec[3]:+.3f},{dec[4]:+.3f}]  "
            f"P(|D|>2bits)={tail:.3f}"
        )
    print("  jitter (pipeline-null prior), 5 seeded replicates:")
    for rep, d in jitter_reps.items():
        a = np.array(d["deltas"])
        print(f"    rep{rep}: n={len(a)}  sd={a.std(ddof=1):.4f}  mean={a.mean():+.4f}")

    print("\n== v18 STATIC FLOOR (I_inc / D_inc, lambda* per resample) ==")
    i0, d0, i_lo, d_lo = i_inc_with_ci(v18_pairs["p"], v18_pairs["q"], v18_pairs["days"])
    print(f"  I_inc = {i0:+.5f} bits (one-sided 95% lower bound {i_lo:+.5f})")
    print(f"  D_inc = {d0:+.5f} bits (one-sided 95% lower bound {d_lo:+.5f})")
    print(
        f"  gate bar (DELTA_BITS) = {DELTA_BITS:.5f}; static v18 clears: "
        f"{i_lo >= DELTA_BITS and d_lo >= DELTA_BITS}"
    )

    print("\n== n_min and duration ==")
    sigma_p = max(sigma_ubs.values())
    which = max(sigma_ubs, key=sigma_ubs.get)
    n_min = math.ceil(((1.645 + 0.842) * sigma_p / DELTA_BITS) ** 2)
    ts = sorted(used_settles)
    span_days = (ts[-1] - ts[0]).total_seconds() / 86400
    full_rate = n_events / span_days if span_days > 0 else 0.0
    recent_cut = ts[-1] - __import__("datetime").timedelta(days=14)
    n_recent = sum(1 for x in ts if x >= recent_cut)
    recent_rate = n_recent / 14.0
    # Block wall-clock uses the RECENT usable rate: 38% of historical events
    # void on thin ladders, so the raw 45/day stream ceiling overstates what
    # actually feeds the gate; the last-14-day usable rate is the honest
    # forward-looking estimate (capped at the ceiling regardless).
    rate = min(recent_rate, ACCRUAL_CEILING)
    measured_rate = full_rate  # kept for the printout
    block_days = n_min / rate
    total_months = H_BLOCKS * block_days / 30.44
    print(f"  sigma_p = {sigma_p:.4f} bits (max over panel: '{which}')")
    print(f"  n_min = ceil(((1.645+0.842)*{sigma_p:.4f}/{DELTA_BITS:.5f})^2) = {n_min:,}")
    print(
        f"  usable accrual: full-span {measured_rate:.1f}/day over {span_days:.0f} days; "
        f"last-14d {recent_rate:.1f}/day; USING {rate:.1f}/day (ceiling {ACCRUAL_CEILING:.0f})"
    )
    print(
        f"  block wall-clock: {block_days:,.0f} days   "
        f"H={H_BLOCKS} total: {total_months:,.1f} months"
    )
    verdict = (
        "TRIPPED — A4 REQUIRED before block 1"
        if total_months > 18
        else "clear — block 1 may be scheduled"
    )
    tag = "" if formal else "   [PRELIMINARY — n < 1,000]"
    print(f"  18-MONTH RULE: {verdict}{tag}")


if __name__ == "__main__":
    main()

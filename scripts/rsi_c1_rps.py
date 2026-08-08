"""C1-RPS — the bounded-scoring variant of calibration study C1 (A4 input).

DEVELOPMENT DATA, zero LLM, read-only. Run on gmk like rsi_c1_calibration.py.

C1 (log-score variant) tripped the 18-month rule by >20x on EVERY panel pair:
per-event categorical log-score deltas between similar densities carry ~0.5
bits of noise around ~0.013 bits of true effect. §0's gate — the BOUNDED
paired event-level RPS comparator — decided at n=1,050 in one month. This
script measures the same panel under that scoring rule, so amendment A4 can
re-base the gate metric on numbers rather than hope.

Scoring: `ranked_probability_score` from sibyl.monitoring.scoreboard_metrics —
the EXACT production convention (normalized, ascending strike order,
lower-is-better). Per-event delta = RPS_inc − RPS_chal (positive = challenger
better), matching §0's sign convention.

Outputs:
  * per-pair delta distributions + sd + day-block 90% UB sigma_RPS
  * jitter-prior sigma (5 seeded replicates, same frozen prior as C1)
  * v18 effect: mean delta + one-sided 95% lower bound (day-block bootstrap)
  * a delta_min-RPS feasibility grid: n_min, block days, total months, and
    attainability (is 2*delta <= v18's measured effect?) per candidate delta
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
from sibyl.monitoring.scoreboard_metrics import ranked_probability_score

DELTA_CANDIDATES = (0.0005, 0.0010, 0.0015, 0.0020, 0.0025)
ACCRUAL_CEILING = 45.0
H_BLOCKS = 12
N_BOOT = 2000
SEED = 20260808


def _v18_params() -> dict:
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
    raise FileNotFoundError("models/crypto_v18/params.json not found")


V18 = _v18_params()


def asset_of(event_ticker: str) -> str | None:
    if "BTC" in event_ticker:
        return "BTC"
    if "ETH" in event_ticker:
        return "ETH"
    return None


def _log_edges(brackets):
    lo = np.array([math.log(b[0]) if b[0] is not None and b[0] > 0 else -np.inf for b in brackets])
    hi = np.array([math.log(b[1]) if b[1] is not None and b[1] > 0 else np.inf for b in brackets])
    return lo, hi


def ladder_probs(vcdf, lo, hi):
    return np.clip(vcdf(hi) - vcdf(lo), 0.0, None)


def fit_lognormal(brackets, probs):
    strikes, cums = [], []
    acc = 0.0
    for (lo, hi), p in zip(brackets, probs):
        acc += p
        if hi is not None and hi > 0 and 0.001 < acc < 0.999:
            strikes.append(math.log(hi))
            cums.append(acc)
    if len(strikes) < 2:
        return None
    z = norm.ppf(cums)
    A = np.vstack([z, np.ones(len(z))]).T
    s0, mu0 = np.linalg.lstsq(A, np.array(strikes), rcond=None)[0]
    s0 = abs(float(s0)) or 0.01
    obs = np.array(probs)
    lo_e, hi_e = _log_edges(brackets)

    def loss(theta):
        mu, ls = theta
        s = math.exp(ls)
        model = ladder_probs(lambda x: norm.cdf((x - mu) / s), lo_e, hi_e)
        tot = model.sum()
        if tot <= 0:
            return 1e9
        return float(((model / tot - obs) ** 2).sum())

    res = minimize(
        loss,
        [float(mu0), math.log(s0)],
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


def challenger_ladder(kind, mu, s, brackets, inc_renorm, asset, rng=None):
    """FULL renormalized challenger ladder (RPS needs the whole CDF)."""
    if kind == "tailflat":
        k = len(inc_renorm)
        return 0.8 * inc_renorm + 0.2 / k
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
    return raw / tot


def day_boot_sd_ub(deltas, days, seed=1):
    by_day = defaultdict(list)
    for d, day in zip(deltas, days):
        by_day[day].append(d)
    blocks = list(by_day.values())
    rng = random.Random(seed)
    sds = []
    for _ in range(N_BOOT):
        flat = [x for _ in range(len(blocks)) for x in blocks[rng.randrange(len(blocks))]]
        a = np.array(flat)
        if len(a) > 2:
            sds.append(float(a.std(ddof=1)))
    sds.sort()
    return sds[int(0.90 * len(sds))]


def day_boot_mean_lb(deltas, days, seed=2):
    by_day = defaultdict(list)
    for d, day in zip(deltas, days):
        by_day[day].append(d)
    blocks = list(by_day.values())
    rng = random.Random(seed)
    means = []
    for _ in range(N_BOOT):
        flat = [x for _ in range(len(blocks)) for x in blocks[rng.randrange(len(blocks))]]
        means.append(float(np.mean(flat)))
    means.sort()
    return means[int(0.05 * N_BOOT)]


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

        def sort_key(r):
            st = (r["strike_type"] or "").lower()
            if st == "less":
                return -math.inf
            return float(r["floor_strike"] if r["floor_strike"] is not None else math.inf)

        snap.sort(key=sort_key)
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
        rps_inc = ranked_probability_score(inc_renorm, ridx)
        if rps_inc is None:
            voided["rps_degenerate"] += 1
            continue
        day = settle[ev].date()
        used_settles.append(settle[ev])

        for kind in panel:
            lad = challenger_ladder(kind, mu, s, brackets, inc_renorm, asset)
            if lad is None:
                continue
            rps_ch = ranked_probability_score(lad, ridx)
            if rps_ch is None:
                continue
            panel[kind]["deltas"].append(rps_inc - rps_ch)  # positive = challenger better
            panel[kind]["days"].append(day)
        for rep in jitter_reps:
            rng = random.Random((SEED, ev, rep).__repr__())
            lad = challenger_ladder("jitter", mu, s, brackets, inc_renorm, asset, rng)
            if lad is None:
                continue
            rps_ch = ranked_probability_score(lad, ridx)
            if rps_ch is None:
                continue
            jitter_reps[rep]["deltas"].append(rps_inc - rps_ch)
            jitter_reps[rep]["days"].append(day)

    n_events = len(used_settles)
    print(f"C1-RPS — {n_events} usable events   voided: {dict(voided)}")
    if n_events < 1000:
        print("  *** n < 1,000 — PRELIMINARY, same caveat as C1 ***")

    print("\n== per-pair RPS-delta distributions (inc − chal; +ve = challenger better) ==")
    results = {}
    for kind, d in panel.items():
        a = np.array(d["deltas"])
        dec = np.percentile(a, [10, 25, 50, 75, 90])
        sd = float(a.std(ddof=1))
        ub = day_boot_sd_ub(d["deltas"], d["days"], seed=hash(kind) % 10_000)
        lb = day_boot_mean_lb(d["deltas"], d["days"], seed=hash(kind) % 7919)
        results[kind] = {"mean": float(a.mean()), "sd": sd, "ub": ub, "lb": lb}
        print(
            f"  {kind:9s} n={len(a)}  mean={a.mean():+.5f}  one-sided95%LB={lb:+.5f}  "
            f"sd={sd:.5f}  sigma 90%UB={ub:.5f}  "
            f"deciles=[{dec[0]:+.4f},{dec[1]:+.4f},{dec[2]:+.4f},{dec[3]:+.4f},{dec[4]:+.4f}]"
        )
    print("  jitter (frozen pipeline-null prior):")
    for rep, d in jitter_reps.items():
        a = np.array(d["deltas"])
        print(f"    rep{rep}: n={len(a)}  sd={a.std(ddof=1):.5f}  mean={a.mean():+.5f}")

    print("\n== delta_min-RPS feasibility grid ==")
    sigma = max(results[k]["ub"] for k in results)
    which = max(results, key=lambda k: results[k]["ub"])
    v18_eff = results["v18"]["mean"]
    ts = sorted(used_settles)
    recent_cut = ts[-1] - __import__("datetime").timedelta(days=14)
    rate = min(sum(1 for x in ts if x >= recent_cut) / 14.0, ACCRUAL_CEILING)
    print(
        f"  sigma_RPS = {sigma:.5f} (max-over-panel 90%UB: '{which}');  "
        f"v18 measured effect = {v18_eff:+.5f};  usable accrual = {rate:.1f}/day"
    )
    print(f"  {'delta':>7} {'n_min':>9} {'block_d':>8} {'months':>7}  attainable(2d<=v18eff)  18mo")
    for delta in DELTA_CANDIDATES:
        n_min = math.ceil(((1.645 + 0.842) * sigma / delta) ** 2)
        bd = n_min / rate
        months = H_BLOCKS * bd / 30.44
        att = "YES" if 2 * delta <= v18_eff else "no"
        ok = "clear" if months <= 18 else "TRIP"
        print(f"  {delta:7.4f} {n_min:9,} {bd:8,.0f} {months:7,.1f}  {att:^22}  {ok}")


main()

"""Coverage simulations for bar v4's bounds (ADR-026 Amendment 2026-10-19, build item 4
and control 4). DESIGN DATA, never gate evidence: no ledger row is read.

THE GENERATOR. ``n_events`` events are placed on a ``n_dates x n_cities`` grid, at most one
per city per date, uniformly without replacement, so the events per date VARY. A
zero-EV trader takes one contract on ``n_trades`` of them, chosen uniformly; every other
event books 0. The trader buys YES at ``price`` with the whole-cent fee f, and its TRUE
win rate is the break-even ``(price + f)/100``, so every trade has expected P&L exactly 0:

- the favourite buyer: YES at 93¢ + 1¢ fee, wins with P = 0.94 (+6¢ / −94¢);
- the longshot buyer: YES at 7¢ + 1¢ fee, wins with P = 0.08 (+92¢ / −8¢).

The outcome of a trade is ``1{Z_e < Φ⁻¹(P)}`` with ``Z_e = √ρ_w·F_d + √(1 − ρ_w)·ε_e``: a
Gaussian copula, so the marginal win rate is P whatever the dependence (zero EV holds
exactly) while the per-date win rate, and so the per-date edge, varies with F_d.
``iid``: ρ_w = 0. ``clustered``: F_d i.i.d. N(0, 1), within-date correlation ρ_w.
``ar1``: F_d an AR(1) across consecutive dates with coefficient φ and unit variance.

THE RULE judged is bar v4's, through the production functions of
:mod:`sibyl.research.weather_venue_bounds`: the date-cluster bootstrap-t (here one θ, so
``c = max(c_own, z(1 − α/K_cum))``) and the empirical-Bernstein range bound on
``X_d = S_d / C``, each > δ = 0; the FULL rule adds the floors (events, dates, per-city,
traded) and the look-firing condition (range term <= the design Δ).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace
from statistics import NormalDist

import numpy as np

from sibyl.research.weather_venue_bounds import (
    cluster_bootstrap_bounds,
    eb_lower_bound,
    lag1_autocorr,
    range_term_cents,
)
from sibyl.research.weather_venue_spec import VENUE_PNL_GATE_V1, VenuePnlGateSpec

#: The amendment's planning design Δ (§Multiplicity): a PLANNING figure, not a registered
#: value. The spec's ``design_delta_cents`` stays unset.
PLANNING_DESIGN_DELTA_CENTS = 20

#: Candidate lag-1 caps ρ₁*: each result reports the full rule's false-pass rate with the
#: cap applied (a look whose measured lag-1 exceeds the cap, or is unmeasurable, fails).
RHO1_CANDIDATES: tuple[float, ...] = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.8, 1.0)

TRADERS: dict[str, tuple[int, int]] = {
    # name: (price paid, fee): the win rate is (price + fee) / 100.
    "favourite": (93, 1),
    "longshot": (7, 1),
}


@dataclass(frozen=True)
class SimDesign:
    n_dates: int
    n_events: int
    n_trades: int
    trader: str
    dependence: str
    n_cities: int = 5
    within_corr: float = 0.3
    ar1: float = 0.0


@dataclass(frozen=True)
class SimResult:
    design: SimDesign
    reps: int
    k_cum: int
    pass_t: float
    pass_eb: float
    pass_both: float
    pass_full: float
    lag1_mean: float | None
    lag1_p95: float | None
    mean_lb_eb: float | None
    #: ``(cap, false-pass rate of the full rule with that lag-1 cap)``, per candidate.
    pass_full_by_cap: tuple[tuple[float, float], ...] = ()


def _date_factor(rng: np.random.Generator, n: int, dependence: str, phi: float) -> np.ndarray:
    if dependence == "ar1":
        f = np.empty(n)
        f[0] = rng.standard_normal()
        sd = math.sqrt(max(1.0 - phi * phi, 0.0))
        eta = rng.standard_normal(n)
        for d in range(1, n):
            f[d] = phi * f[d - 1] + sd * eta[d]
        return f
    return rng.standard_normal(n)


def draw(
    design: SimDesign, rng: np.random.Generator
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """One simulated look: ``(date of each event, city of each event, G of each event,
    traded mask)``, G in integer cents."""
    d, c = design.n_dates, design.n_cities
    if design.n_events > d * c:
        raise ValueError("more events than date x city slots")
    if design.n_trades > design.n_events:
        raise ValueError("more trades than events")
    slots = rng.choice(d * c, size=design.n_events, replace=False)
    dates, cities = slots // c, slots % c
    traded = np.zeros(design.n_events, dtype=bool)
    traded[rng.choice(design.n_events, size=design.n_trades, replace=False)] = True
    price, fee = TRADERS[design.trader]
    p_win = (price + fee) / 100.0
    rho_w = 0.0 if design.dependence == "iid" else design.within_corr
    f = _date_factor(rng, d, design.dependence, design.ar1)
    z = math.sqrt(rho_w) * f[dates] + math.sqrt(1.0 - rho_w) * rng.standard_normal(design.n_events)
    win = z < NormalDist().inv_cdf(p_win)
    g = np.where(traded, np.where(win, 100 - price - fee, -price - fee), 0).astype(np.int64)
    return dates, cities, g, traded


def judge(
    dates: np.ndarray,
    cities: np.ndarray,
    g: np.ndarray,
    traded: np.ndarray,
    *,
    n_cities: int,
    k_cum: int,
    rng: np.random.Generator,
    n_boot: int,
    spec: VenuePnlGateSpec,
    design_delta: float,
) -> tuple[bool, bool, bool, float | None, float | None]:
    """``(t > δ, EB > δ, the full rule, lag-1, LB_EB)`` for one simulated look, through the
    production bounds. The resample draws the look's DATES (those with an event)."""
    present = np.unique(dates)
    remap = {int(x): i for i, x in enumerate(present)}
    di = np.asarray([remap[int(x)] for x in dates])
    n = present.shape[0]
    sums = np.bincount(di, weights=g.astype(np.float64), minlength=n)
    sizes = np.bincount(di, minlength=n).astype(np.float64)
    idx = rng.integers(0, n, size=(n_boot, n))
    b = cluster_bootstrap_bounds(
        {"x": sums}, sizes, idx, joint=["x"], alpha=spec.alpha, k_cum=k_cum
    )
    lb_t = b.lbs["x"]
    eb = eb_lower_bound(sums / n_cities, k_cum, spec)
    t_ok = lb_t is not None and lb_t > spec.delta_cents
    eb_ok = eb is not None and eb.lb > spec.delta_cents
    per_city = np.bincount(cities, minlength=n_cities)
    rt = range_term_cents(n, k_cum, spec)
    floors = (
        g.shape[0] >= spec.min_events
        and n >= spec.min_dates
        and bool(np.all(per_city >= spec.min_events_per_city))
        and int(traded.sum()) >= spec.min_traded_events
        and rt is not None
        and rt <= design_delta
    )
    return (
        t_ok,
        eb_ok,
        bool(floors and t_ok and eb_ok),
        lag1_autocorr(sums / n_cities),
        (None if eb is None else eb.lb),
    )


def simulate(
    design: SimDesign,
    *,
    reps: int,
    seed: int,
    k_cum: int | None = None,
    n_boot: int | None = None,
    spec: VenuePnlGateSpec = VENUE_PNL_GATE_V1,
    design_delta: float = PLANNING_DESIGN_DELTA_CENTS,
) -> SimResult:
    """False-pass rates of one design over ``reps`` looks. ``n_boot`` defaults to the
    spec's; the resample is numpy's (a simulation needs no cross-version reproducibility),
    drawn over DATES."""
    k = spec.k_cum_start if k_cum is None else k_cum
    boots = spec.n_boot if n_boot is None else n_boot
    rng = np.random.default_rng(seed)
    t = e = both = full = 0
    capped = [0] * len(RHO1_CANDIDATES)
    lags: list[float] = []
    lbs: list[float] = []
    for _ in range(reps):
        dates, cities, g, traded = draw(design, rng)
        t_ok, eb_ok, ok, lag, lb = judge(
            dates, cities, g, traded, n_cities=design.n_cities, k_cum=k, rng=rng,
            n_boot=boots, spec=spec, design_delta=design_delta,
        )  # fmt: skip
        t += t_ok
        e += eb_ok
        both += t_ok and eb_ok
        full += ok
        if lag is not None:
            lags.append(lag)
            if ok:
                for i, cap in enumerate(RHO1_CANDIDATES):
                    capped[i] += lag <= cap
        if lb is not None:
            lbs.append(lb)
    lag_arr = np.asarray(lags)
    return SimResult(
        design=design,
        reps=reps,
        k_cum=k,
        pass_t=t / reps,
        pass_eb=e / reps,
        pass_both=both / reps,
        pass_full=full / reps,
        lag1_mean=float(lag_arr.mean()) if lags else None,
        lag1_p95=float(np.quantile(lag_arr, 0.95)) if lags else None,
        mean_lb_eb=float(np.mean(lbs)) if lbs else None,
        pass_full_by_cap=tuple(
            (cap, n / reps) for cap, n in zip(RHO1_CANDIDATES, capped, strict=True)
        ),
    )


def control4_designs(
    firing_dates: int, *, trades: Sequence[int] = (10, 20, 50, 100, 150)
) -> list[SimDesign]:
    """Control 4's grid: both traders, every trade count, i.i.d., date-clustered and AR(1)
    outcomes, at the floors (40 dates, 150 events), at the 450-event cut-off (90 dates at 5
    events a date) and at the look's firing point (``firing_dates``, 600 events)."""
    points = ((40, 150), (90, 450), (firing_dates, 600))
    deps = (("iid", 0.0), ("clustered", 0.0), ("ar1", 0.5))
    out = []
    for n_dates, n_events in points:
        for trader in TRADERS:
            for n in trades:
                for dep, phi in deps:
                    out.append(SimDesign(n_dates, n_events, n, trader, dep, ar1=phi))
    return out


def with_ar1(design: SimDesign, phi: float) -> SimDesign:
    return replace(design, dependence="ar1", ar1=phi)

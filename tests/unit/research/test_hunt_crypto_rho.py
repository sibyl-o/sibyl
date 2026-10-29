"""sibyl.research.hunt_crypto_rho: the pre-registered L* estimators on synthetic panels whose
dependence is KNOWN, and the per-event PIT / reference-strategy values on hand-built ladders."""

from __future__ import annotations

from datetime import datetime, timedelta
from statistics import NormalDist
from typing import Any

import numpy as np
import pytest

from sibyl.learning.alpha_event_ledger import kalshi_fee_cents
from sibyl.research import hunt_crypto_rho as hr
from sibyl.research.hunt_clusters import ET

N_BOOT = 400  # the rule's own N_BOOT is 2000; the synthetic effects are far from the bounds


# ── synthetic panels ──────────────────────────────────────────────────────────────────────


def synth(days: int, *, phi: float = 0.0, day_sd: float = 0.0, only: str | None = None,
          seed: int = 1) -> list[hr.EventObs]:  # fmt: skip
    """Hourly BTC + ETH events (the 17:00 slot skipped, as the population does). A shared
    AR(1) hourly factor with coefficient ``phi`` and an ET-day shock of sd ``day_sd`` drive
    every quantity (or only ``only``; the others are then i.i.d.)."""
    rng = np.random.default_rng(seed)
    t0 = datetime(2025, 1, 1, tzinfo=ET)
    out: list[hr.EventObs] = []
    e = 0.0
    for d in range(days):
        shock = rng.normal() * day_sd
        for h in range(24):
            e = phi * e + np.sqrt(1 - phi**2) * rng.normal()
            if h == 17:
                continue
            close = (t0 + timedelta(days=d)).replace(hour=h)
            for s in ("KXBTC", "KXETH"):
                common = e + shock + 0.3 * rng.normal()
                vals = {q: (common if only in (None, q) else 0.0) + 0.5 * rng.normal()
                        for q in hr.QUANTITIES}  # fmt: skip
                out.append(hr.EventObs(f"{s}-{d}-{h}", s, close, vals))
    return out


def day_regime(days: int, *, phi: float, sigma: float, seed: int) -> list[hr.EventObs]:
    """tau's #2739 probe: every hour of every day, BTC + ETH; ``z = r_day + N(0, 1)`` with
    ``r_day`` a day-level AR(1) (``phi``, innovation sd ``sigma``, started stationary); every
    other quantity i.i.d. N(0, 1). ``phi = 0`` is the i.i.d. control."""
    rng = np.random.default_rng(seed)
    t0 = datetime(2025, 1, 1, tzinfo=ET)
    r = rng.normal() * sigma / np.sqrt(1 - phi**2)
    out: list[hr.EventObs] = []
    for d in range(days):
        r = phi * r + sigma * rng.normal()
        for h in range(24):
            close = (t0 + timedelta(days=d)).replace(hour=h)
            for s in ("KXBTC", "KXETH"):
                vals = {q: rng.normal() for q in hr.QUANTITIES}
                vals["z"] += r
                out.append(hr.EventObs(f"{s}-{d}-{h}", s, close, vals))
    return out


def first_passing(r: dict[str, object]) -> int | None:
    """The smallest L whose OWN within-day verdict passes. The 400-day panels below pin the
    per-L gates; the rule (coarser L's point evidence) is pinned by ``choose_l`` and the
    522-day tests."""
    by_l = r["by_l"]
    assert isinstance(by_l, dict)
    return next((int(k) for k, v in by_l.items() if v["passes"]), None)


def true_vr(phi: float, sigma: float, m: int, n_e: int = 48) -> float:
    """The analytic VR(m) of the ET-day sums of z in :func:`day_regime` (48 events a day)."""
    var_r = sigma**2 / (1 - phi**2)
    g0 = n_e**2 * var_r + n_e
    return 1 + (2 / m) * sum((m - k) * n_e**2 * var_r * phi**k for k in range(1, m)) / g0


# ── the rule at TRAIN's length (tau's #2739 power ruling) ─────────────────────────────────
# TRAIN has ~522 hourly ET days (2025-01-15..2026-06-21). The rule must certify i.i.d. data
# there, capture short cross-day memory in κ, and refuse what it cannot charge.

TRAIN_DAYS = 522


# Measured on the Mac: ~10 s quiet, 15.1 s at load average 9 (16 x measure() at the
# rule's 2000 replicates); CI's runners share gmk's cores, so the global 60 s is tight.
@pytest.mark.timeout(120)
def test_iid_at_train_length_certifies_at_least_14_of_16_seeds() -> None:
    """At the rule's own 2000 replicates (κ is a 0.99 quantile; 400 would be noisy)."""
    reports = [hr.measure(day_regime(TRAIN_DAYS, phi=0.0, sigma=0.0, seed=200 + s),
                          n_boot=hr.N_BOOT) for s in range(16)]  # fmt: skip
    certified = [r for r in reports if r["status"] == hr.STATUS_CERTIFIED]
    assert len(certified) >= 14
    for r in certified:
        assert r["l_star"] in hr.ELIGIBLE_L
        assert hr.KAPPA_FLOOR <= r["kappa"] <= hr.KAPPA_CAP
        assert hr.DE_FLOOR <= r["de_ub"] <= hr.DE_BOUND
        assert r["variance_inflation"] == pytest.approx(r["kappa"] * r["de_ub"])


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_short_cross_day_memory_is_captured_in_kappa(seed: int) -> None:
    """Day AR(1) at phi 0.7 (true VR(14) ~1.50): κ carries it (>= 0.8 of the truth), under
    the cap, so it is CHARGED, not refused."""
    r = hr.measure(day_regime(TRAIN_DAYS, phi=0.7, sigma=0.0416, seed=seed), n_boot=N_BOOT)
    kappa = r["cross_day"]["kappa_measured"]
    assert kappa >= 0.8 * true_vr(0.7, 0.0416, 14)
    assert kappa <= hr.KAPPA_CAP and r["status"] != hr.STATUS_CROSS_DAY


def test_kappa_above_the_cap_is_uncertified_cross_day_with_no_fallback() -> None:
    """Day AR(1) at phi 0.7, sigma 0.06 (true VR(14) ~1.90): this seed measures κ ~2.27."""
    r = hr.measure(day_regime(TRAIN_DAYS, phi=0.7, sigma=0.06, seed=1), n_boot=N_BOOT)
    assert r["cross_day"]["kappa_measured"] > hr.KAPPA_CAP
    assert (r["status"], r["l_star"], r["certified"]) == (hr.STATUS_CROSS_DAY, None, False)
    assert r["kappa"] is None and r["de_ub"] is None and r["variance_inflation"] is None


def test_slow_memory_is_under_captured_the_documented_limit() -> None:
    """tau's phi 0.99 probe: the long-run inflation (VR over a year) is ~9x, VR(7)/VR(14) see
    a fraction of it. This test states the limit, it does not pretend the gate covers it:
    holdout plus forward temporal separation is the guard."""
    r = hr.measure(day_regime(TRAIN_DAYS, phi=0.99, sigma=0.005, seed=1), n_boot=N_BOOT)
    long_run = true_vr(0.99, 0.005, 365)
    assert long_run > 9
    assert r["cross_day"]["kappa_measured"] < long_run / 4


def test_coarse_point_evidence_refuses_a_fine_l_its_bounds_cannot_reject() -> None:
    """An overnight link (hour 12 of day d with hour 0 of day d+1): never two ADJACENT 2-h
    blocks and never two blocks of one day, so L=2's lag-1 and design effect pass; at L=12
    it is the PM -> next-AM pair, a lag-1 POINT ~0.15. L=2 must not certify."""
    rng = np.random.default_rng(1)
    t0 = datetime(2025, 1, 1, tzinfo=ET)
    obs: list[hr.EventObs] = []
    v_prev = rng.normal() * 1.5
    for d in range(1000):
        v = rng.normal() * 1.5
        for h in range(24):
            close = (t0 + timedelta(days=d)).replace(hour=h)
            shock = v_prev if h == 0 else v if h == 12 else 0.0
            for s in ("KXBTC", "KXETH"):
                vals = {q: shock + rng.normal() for q in hr.QUANTITIES}
                obs.append(hr.EventObs(f"{s}-{d}-{h}", s, close, vals))
        v_prev = v
    r = hr.measure(obs, n_boot=N_BOOT)
    assert r["by_l"]["2"]["passes"]  # L=2's own bounds cannot reject it
    assert r["by_l"]["12"]["rho_max_point"] > hr.RHO_BOUND and not r["by_l"]["12"]["no_evidence"]
    assert r["status"] == hr.STATUS_NO_L or (r["l_star"] or 0) > 12


# ── κ ─────────────────────────────────────────────────────────────────────────────────────


def _ma(n: int, coefs: dict[int, float], seed: int) -> np.ndarray:
    e = np.random.default_rng(seed).normal(size=n + 20)
    return sum(c * e[20 - k : 20 - k + n] for k, c in coefs.items())  # type: ignore[no-any-return]


def test_kappa_is_the_max_of_vr7_and_vr14_each_deciding_in_its_own_fixture() -> None:
    order = hr.day_order(4000, N_BOOT)
    # a lag-10 echo: lags 1-6 clean (VR7 ~1), VR(14) weights lag 10
    late = hr.cross_day(_ma(4000, {0: 1.0, 10: 0.8}, 1), order)
    # short positive memory, cancelled at lags 8-9: VR(7) > VR(14)
    early = hr.cross_day(_ma(4000, {0: 1.0, 1: 0.8, 8: -0.6, 9: -0.6}, 2), order)
    for gate, decider, other in ((late, "14", "7"), (early, "7", "14")):
        assert gate["vr"][decider]["upper"] > gate["vr"][other]["upper"]
        assert gate["kappa"] == gate["vr"][decider]["upper"]


def test_kappa_is_floored_and_undefined_kappa_fails_closed() -> None:
    assert hr.kappa_of({"z": {"kappa": 0.7}, "a": {"kappa": 0.9}}) == hr.KAPPA_FLOOR == 1.0
    assert hr.kappa_of({"z": {"kappa": 1.3}, "a": {"kappa": 1.6}}) == 1.6  # the MAX
    assert hr.kappa_of({"z": {"kappa": 1.3}, "a": {"kappa": None}}) is None
    assert hr.kappa_of({}) is None
    short = hr.cross_day(np.ones(hr.MIN_DAYS - 1), hr.day_order(hr.MIN_DAYS - 1, 20))
    assert short["kappa"] is None


def test_the_cap_is_inclusive() -> None:
    assert hr.KAPPA_CAP == 2.0
    assert hr.KAPPA_CAP == hr.hunt_clusters.KAPPA_CAP and hr.DE_BOUND == hr.hunt_clusters.DE_UB_CAP


def test_the_variance_ratio_reads_a_known_series() -> None:
    order = hr.day_order(9, 5)
    y = np.array([1.0, -1, 1, -1, 1, -1, 1, -1, 1])  # alternating: 7-day sums are +-1
    vr = hr.variance_ratio(y, order, 7)
    var_w = np.var([1.0, -1, 1], ddof=1)
    assert vr.point == pytest.approx(var_w / (7 * np.var(y, ddof=1))) and vr.n == 3
    y[4] = np.nan  # every window touching day 4 is dropped
    assert hr.variance_ratio(y, order, 7).n == 0


def test_the_moving_block_bootstrap_keeps_runs_of_days() -> None:
    order = hr.day_order(100, 20, block=hr.MBB_BLOCK_DAYS)
    assert (order[0] == np.arange(100)).all() and order.shape == (21, 100)
    steps = np.diff(order[1:], axis=1) % 100
    assert (steps[:, : hr.MBB_BLOCK_DAYS - 1] == 1).all()  # the first run is consecutive
    assert (hr.day_counts(order).sum(axis=1) == 100).all()
    assert hr.MBB_BLOCK_DAYS >= 7


# ── the monotone tripwire ─────────────────────────────────────────────────────────────────

ALL = {L: True for L in hr.ELIGIBLE_L}


@pytest.mark.parametrize(
    ("passes", "no_evidence", "l_star"),
    [
        (ALL, ALL, 2),
        # coarser L only UNDERPOWERED (own upper bounds fail, points clean): still certifies
        ({**ALL, 12: False, 24: False}, ALL, 2),
        # tau's reproduction 2/3/8 pass, 4/6/12/24 fail on upper bounds, no point evidence
        ({2: True, 3: True, 4: False, 6: False, 8: True, 12: False, 24: False}, ALL, 2),
        # point evidence at 12 (so its own upper bound fails too): every L below it is
        # refused; 24 passes and nothing above it shows evidence
        ({**ALL, 12: False}, {**ALL, 12: False}, 24),
        ({**ALL, 12: False, 24: False}, {**ALL, 12: False}, None),
        # the fine L's OWN upper bound must pass (its point is not enough)
        ({**ALL, 2: False}, ALL, 3),
        # a missing verdict is a failure: an L with no own verdict never certifies, and a
        # coarser L with no evidence verdict blocks every finer L
        ({L: True for L in hr.ELIGIBLE_L if L != 2}, ALL, 3),
        ({}, ALL, None),
        (ALL, {L: True for L in hr.ELIGIBLE_L if L != 8}, 8),
    ],
)
def test_a_fine_l_needs_its_own_bounds_and_no_coarser_point_evidence(
    passes: dict[int, bool], no_evidence: dict[int, bool], l_star: int | None
) -> None:
    assert hr.choose_l(passes, no_evidence) == l_star


# ── the within-day gates ──────────────────────────────────────────────────────────────────


def test_independent_events_pass_the_smallest_eligible_l_within_day() -> None:
    r = hr.measure(synth(400), n_boot=N_BOOT)
    assert first_passing(r) == 2
    assert r["by_l"]["2"]["rho_max_upper"] <= hr.RHO_BOUND


def test_injected_lag1_correlation_pushes_l_up() -> None:
    """AR(1) at phi 0.5: consecutive 2-h block sums correlate ~0.375, 4-h ~0.21, 8-h ~0.10,
    so the rule must climb past them. 8-h sits AT the bound, so 8 or 12, never below."""
    r = hr.measure(synth(400, phi=0.5), n_boot=N_BOOT)
    assert first_passing(r) in (8, 12)
    for small in ("2", "3", "4", "6"):
        assert not r["by_l"][small]["passes"]
        assert r["by_l"][small]["rho_max_point"] > hr.RHO_BOUND


def test_a_day_level_component_fails_every_sub_day_l_on_both_gates() -> None:
    r = hr.measure(synth(400, day_sd=0.5), n_boot=N_BOOT)
    for small in ("2", "3", "4", "6", "8", "12"):
        q = r["by_l"][small]["quantities"]["z"]
        assert q["design_effect"]["upper"] > hr.DE_BOUND and not q["passes"]


def test_the_rule_takes_the_max_over_quantities_never_a_mean() -> None:
    """Only |z| carries the hourly dependence (as §2's |return| autocorrelation suggests);
    five clean quantities must not outvote it."""
    r = hr.measure(synth(400, phi=0.5, only="a"), n_boot=N_BOOT)
    assert (first_passing(r) or 0) > 2
    two = r["by_l"]["2"]
    lag1 = {q: v["lag1"] for q, v in two["quantities"].items()}
    clean = [q for q in hr.QUANTITIES if q != "a"]
    assert all(lag1[q]["upper"] <= hr.RHO_BOUND for q in clean)
    assert lag1["a"]["upper"] > hr.RHO_BOUND and not two["passes"]
    points = [v["point"] for v in lag1.values()]
    assert sum(points) / len(points) < hr.RHO_BOUND  # a mean would have passed L=2
    assert two["rho_max_point"] == lag1["a"]["point"]


def test_the_design_effect_alone_can_refuse_an_l_the_lag1_gate_passes() -> None:
    """A daily shock on hours 0-5 and 12-17 only: at L=6 it lands in blocks 0 and 2, never
    in two ADJACENT blocks, so lag-1 sees nothing and only the design effect refuses L=6."""
    rng = np.random.default_rng(5)
    t0 = datetime(2025, 1, 1, tzinfo=ET)
    obs = []
    for d in range(400):
        shock = rng.normal()
        for h in range(24):
            if h == 17:
                continue
            close = (t0 + timedelta(days=d)).replace(hour=h)
            hit = shock if h < 6 or 12 <= h < 18 else 0.0
            for s in ("KXBTC", "KXETH"):
                vals = {q: hit + rng.normal() for q in hr.QUANTITIES}
                obs.append(hr.EventObs(f"{s}-{d}-{h}", s, close, vals))
    r = hr.measure(obs, n_boot=N_BOOT)
    six = r["by_l"]["6"]
    assert six["rho_max_upper"] <= hr.RHO_BOUND  # the lag-1 gate alone would take L=6
    assert not six["passes"]
    assert all(q["design_effect"]["upper"] > hr.DE_BOUND for q in six["quantities"].values())


@pytest.mark.parametrize(("n_days", "ok"), [(hr.MIN_DAYS - 1, False), (hr.MIN_DAYS, True)])
def test_a_bound_counts_only_on_min_days(n_days: int, ok: bool) -> None:
    assert hr.Bound(0.0, 0.0, n_days, 10_000).ok(hr.RHO_BOUND) is ok
    assert hr.Bound(0.0, hr.RHO_BOUND, n_days, 10_000).ok(hr.RHO_BOUND) is ok  # <= the bound
    assert not hr.Bound(0.0, hr.RHO_BOUND + 1e-9, n_days, 10_000).ok(hr.RHO_BOUND)
    assert not hr.Bound(0.0, None, n_days, 10_000).ok(hr.RHO_BOUND)


def test_too_few_days_certify_nothing_and_never_fall_back() -> None:
    r = hr.measure(synth(hr.MIN_DAYS - 5), n_boot=N_BOOT)
    assert (r["status"], r["l_star"], r["certified"]) == (hr.STATUS_CROSS_DAY, None, False)
    assert not any(v["passes"] for v in r["by_l"].values())


def test_l1_is_never_a_candidate() -> None:
    r = hr.measure(synth(60), n_boot=50)
    assert "1" not in r["by_l"] and list(r["by_l"]) == [str(x) for x in hr.ELIGIBLE_L]
    assert hr.ELIGIBLE_L == (2, 3, 4, 6, 8, 12, 24)


def test_the_report_is_deterministic_and_states_its_rule() -> None:
    obs = synth(40)
    a, b = hr.measure(obs, n_boot=50), hr.measure(obs, n_boot=50)
    assert a == b
    assert a["rule"]["rho_bound"] == 0.10 and a["rule"]["design_effect_bound"] == 1.2
    assert a["rule"]["seed"] == hr.SEED and a["rule"]["upper_quantile"] == 0.95
    assert set(a["cross_hour"]) == {"1", "2", "3", "4", "5", "6"}
    assert set(a["same_hour_cross_series"]) == set(hr.QUANTITIES)
    assert a["rule"]["vr_windows"] == [7, 14]
    assert a["span"] == {"first_day": "2025-01-01", "last_day": "2025-02-09", "n_days": 40}
    assert a["rule"]["kappa_floor"] == 1.0 and a["rule"]["kappa_cap"] == 2.0
    assert a["rule"]["mbb_block_days"] == hr.MBB_BLOCK_DAYS
    assert set(a["cross_day"]["quantities"]) == set(hr.QUANTITIES)


def test_the_same_hour_cross_series_correlation_sees_a_shared_factor() -> None:
    r = hr.measure(synth(60), n_boot=50)
    assert r["same_hour_cross_series"]["z"]["point"] > 0.5  # the common factor


def test_cross_midnight_blocks_are_consecutive() -> None:
    """At L=24 the only lag-1 pairs are day d -> day d+1."""
    x = np.array([[1.0], [2.0], [3.0], [5.0]])
    b = hr.lag_corr(x, 1, hr.day_weights(4, 10))
    assert b.n == 3 and b.point == pytest.approx(np.corrcoef([1, 2, 3], [2, 3, 5])[0, 1])


def test_the_design_effect_is_one_for_independent_blocks_and_grows_with_covariance() -> None:
    rng = np.random.default_rng(3)
    w = hr.day_weights(500, 200)
    indep = rng.normal(size=(500, 3))
    assert hr.design_effect(indep, w).point == pytest.approx(1.0, abs=0.15)
    # blocks 0 and 2 share a component (not adjacent, so a lag-1 statistic misses it)
    shared = rng.normal(size=500)
    linked = indep + np.column_stack([shared, np.zeros(500), shared])
    de = hr.design_effect(linked, w)
    assert de.point is not None and de.point > hr.DE_BOUND
    one_block = rng.normal(size=(500, 1))
    assert hr.design_effect(one_block, w).point == pytest.approx(1.0)


def test_the_design_effect_counts_complete_days_only() -> None:
    x = np.ones((40, 2))
    x[::2, 1] = np.nan
    x[1::2] += np.arange(20)[:, None]
    assert hr.design_effect(x, hr.day_weights(40, 10)).n_days == 20


# ── one event ─────────────────────────────────────────────────────────────────────────────

CLOSE = "2026-06-15T18:00:00Z"  # 14:00 EDT
CLOSE_TS = 1781546400
LEAD = CLOSE_TS - hr.LEAD_S


def _rung(i: int, result: str, **over: Any) -> dict[str, Any]:
    lo = 100000 + 100 * i
    return {"series": "KXBTC", "event_ticker": "KXBTC-26JUN1514",
            "ticker": f"KXBTC-26JUN1514-B{lo}", "strike_type": "between",
            "floor_strike": str(lo), "cap_strike": f"{lo + 99}.99", "result": result,
            "expiration_value": None, "close_time": CLOSE, **over}  # fmt: skip


def _candle(m: dict[str, Any], bid: int, ask: int, t: int = LEAD, **over: Any) -> dict[str, Any]:
    return {"ticker": m["ticker"], "end_period_ts": t,
            "yes_bid_close_dollars": f"{bid / 100:.4f}", "yes_ask_close_dollars": f"{ask / 100:.4f}",
            "has_bid": bid != 0, "has_ask": ask != 100, **over}  # fmt: skip


def _ladder(
    win: int | None, quotes: list[tuple[int, int]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:  # noqa: E501
    ms = [_rung(i, "yes" if i == win else "no") for i in range(len(quotes))]
    return ms, [_candle(m, b, a) for m, (b, a) in zip(ms, quotes, strict=True)]


QUOTES = [(9, 11), (19, 21), (39, 41), (19, 21), (9, 11)]  # mids 10, 20, 40, 20, 10


def test_the_pit_residual_of_the_winning_rung() -> None:
    o = hr.event_obs(*_ladder(3, QUOTES))
    assert isinstance(o, hr.EventObs)
    u = 0.1 + 0.2 + 0.4 + 0.2 / 2  # mass below + half the winner's
    assert o.values["z"] == pytest.approx(NormalDist().inv_cdf(u))
    assert o.values["a"] == pytest.approx(abs(o.values["z"]))
    assert o.band is None and o.series == "KXBTC" and o.close.hour == 14


def test_the_reference_strategies_pay_the_harness_net() -> None:
    o = hr.event_obs(*_ladder(2, QUOTES))  # the modal (= median) rung wins
    assert isinstance(o, hr.EventObs)
    v = o.values
    assert v["yes_modal"] == 100 - 41 - kalshi_fee_cents(41, 1) - 1
    assert v["no_modal"] == 0 - (100 - 39) - kalshi_fee_cents(61, 1) - 1
    assert v["yes_up2"] == 0 - 11 - kalshi_fee_cents(11, 1) - 1  # rung 4
    assert v["yes_dn2"] == 0 - 11 - kalshi_fee_cents(11, 1) - 1  # rung 0


def test_a_strategy_off_the_held_band_or_without_its_quote_has_no_value() -> None:
    ms, cs = _ladder(1, [(19, 21), (39, 41), (19, 21)])  # median rung 1: no rung 3 or -1
    cs[1] = _candle(ms[1], 0, 41)  # no bid on the modal rung: no NO trade
    o = hr.event_obs(ms, cs)
    assert isinstance(o, hr.EventObs)
    assert "yes_up2" not in o.values and "yes_dn2" not in o.values
    assert "no_modal" not in o.values and "yes_modal" in o.values


def test_the_ladder_is_read_at_the_lead_never_after_it() -> None:
    """A candle one second past close - LEAD_S (a later, outcome-closer quote) is ignored;
    an earlier one is superseded by the one at the lead."""
    ms, cs = _ladder(0, QUOTES)
    late = [_candle(m, 97, 99, t=LEAD + 1) if i == 0 else _candle(m, 0, 2, t=LEAD + 1)
            for i, m in enumerate(ms)]  # fmt: skip
    early = [_candle(m, 50, 52, t=LEAD - 600) for m in ms]
    base = hr.event_obs(ms, cs)
    assert isinstance(base, hr.EventObs)
    assert hr.event_obs(ms, early + cs + late) == base


def test_the_latest_candle_at_or_before_the_lead_counts() -> None:
    ms, _ = _ladder(4, QUOTES)
    cs = [_candle(m, b, a, t=LEAD - 120) for m, (b, a) in zip(ms, QUOTES, strict=True)]
    o = hr.event_obs(ms, cs)
    assert isinstance(o, hr.EventObs) and o.values["z"] == pytest.approx(NormalDist().inv_cdf(0.95))


@pytest.mark.parametrize(
    ("value", "band", "u"),
    [("99950.00", "winner_below_band", 0.0), ("100600.00", "winner_above_band", 1.0)],
)
def test_a_winner_outside_the_held_band_is_clipped_and_counted(value: str, band: str,
                                                               u: float) -> None:  # fmt: skip
    ms, cs = _ladder(None, QUOTES)
    ms = [{**m, "expiration_value": value} for m in ms]
    o = hr.event_obs(ms, cs)
    assert isinstance(o, hr.EventObs) and o.band == band
    clip = hr.U_CLIP if u == 0 else 1 - hr.U_CLIP
    assert o.values["z"] == pytest.approx(NormalDist().inv_cdf(clip))
    assert o.values["no_modal"] > 0 and o.values["yes_modal"] < 0


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (
            lambda ms, cs: ([{**m, "close_time": "2026-06-15T21:00:00Z"} for m in ms], cs),
            "daily_slot",
        ),  # 17:00 EDT
        (lambda ms, cs: ([{**m, "result": ""} for m in ms], cs), "unsettled"),
        (lambda ms, cs: ([{**m, "result": "yes"} for m in ms], cs), "multiple_yes"),
        (lambda ms, cs: ([{**m, "result": "no"} for m in ms], cs), "no_outcome"),
        (
            lambda ms, cs: (
                [{**m, "result": "no", "expiration_value": "100250.00"} for m in ms],
                cs,
            ),
            "result_mismatch",
        ),
        (lambda ms, cs: (ms, cs[1:]), "no_quote_at_lead"),
        (lambda ms, cs: (ms, [{**c, "end_period_ts": LEAD + 60} for c in cs]), "no_quote_at_lead"),
        (lambda ms, cs: ([{**m, "close_time": "2026-06-15T18:00:00"} for m in ms], cs), "no_close"),
        (lambda ms, cs: ([{**ms[0], "strike_type": "range"}, *ms[1:]], cs), "bad_strike"),
        (lambda ms, cs: ([{**ms[0], "event_ticker": "KXBTC-OTHER"}, *ms[1:]], cs), "mixed_event"),
        (lambda ms, cs: ([], cs), "no_markets"),
    ],
)
def test_an_event_without_an_honest_value_is_a_census_reason(mutate: Any, reason: str) -> None:
    assert hr.event_obs(*mutate(*_ladder(2, QUOTES))) == reason


def test_a_design_effect_below_one_is_charged_as_one() -> None:
    """Opposite shocks at hours 3 and 15 make the day sum LESS variable than its blocks (DE
    upper bound < 1): DE_ub is floored at 1, a negative covariance credits nothing."""
    rng = np.random.default_rng(1)
    t0 = datetime(2025, 1, 1, tzinfo=ET)
    obs: list[hr.EventObs] = []
    for d in range(TRAIN_DAYS):
        w = rng.normal() * 1.5
        for h in range(24):
            close = (t0 + timedelta(days=d)).replace(hour=h)
            shock = w if h == 3 else -w if h == 15 else 0.0
            for s in ("KXBTC", "KXETH"):
                vals = {q: shock + rng.normal() for q in hr.QUANTITIES}
                obs.append(hr.EventObs(f"{s}-{d}-{h}", s, close, vals))
    r = hr.measure(obs, n_boot=N_BOOT)
    assert r["status"] == hr.STATUS_CERTIFIED
    assert r["by_l"][str(r["l_star"])]["de_max_upper"] < 1.0
    assert r["de_ub"] == hr.DE_FLOOR == 1.0
    assert r["variance_inflation"] == pytest.approx(r["kappa"])


def test_the_evidence_flag_reads_points_never_upper_bounds() -> None:
    """``no_evidence`` is exactly (lag-1 point <= 0.10 and DE point <= 1.2) at every L, and
    the sample holds an L where the DE point passes while its upper bound does not, so a
    swap to upper bounds would show."""
    discriminating = 0
    for seed in (202, 203):
        r = hr.measure(day_regime(TRAIN_DAYS, phi=0.0, sigma=0.0, seed=seed), n_boot=N_BOOT)
        for v in r["by_l"].values():
            want = v["rho_max_point"] <= hr.RHO_BOUND and v["de_max_point"] <= hr.DE_BOUND
            assert v["no_evidence"] is want
            if v["de_max_point"] <= hr.DE_BOUND < v["de_max_upper"]:
                discriminating += 1
    assert discriminating > 0


# ── κ's coverage at TRAIN's length (tau's #2739 coverage review) ─────────────────────────


def _ar1(rng: np.random.Generator, n: int, phi: float) -> np.ndarray:
    e = rng.standard_normal(n + 200)
    y = np.zeros_like(e)
    for t in range(1, len(e)):
        y[t] = phi * y[t - 1] + e[t]
    return y[200:]


def _true_vr_ar1(phi: float, m: int) -> float:
    k = np.arange(1, m)
    return float(1 + 2 * np.sum((1 - k / m) * phi**k))


CALIBRATION_RUNS = 300


@pytest.mark.parametrize("phi", [0.0, 0.2, 0.3])
def test_kappas_vr_upper_bound_covers_at_train_length(phi: float) -> None:
    """At D=522 with the rule's own bootstrap (2000 replicates, 28-day runs), the VR(7) and
    VR(14) upper bounds cover the true VR in >= 0.92 of runs. A nominal 0.95 percentile
    covered 0.84-0.89 here and the 0.975 percentile 0.89-0.93 (the bootstrap's spread is
    ~0.89 of the truth), so κ would be charged low."""
    order = hr.day_order(TRAIN_DAYS, hr.N_BOOT)
    rng = np.random.default_rng(11)
    hits = {7: 0, 14: 0}
    for _ in range(CALIBRATION_RUNS):
        y = _ar1(rng, TRAIN_DAYS, phi)
        bounds = hr.variance_ratios(y, order, tuple(hits))  # one gather for both windows
        for m in hits:
            upper = bounds[m].upper
            assert upper is not None
            hits[m] += upper >= _true_vr_ar1(phi, m)
    coverage = {m: h / CALIBRATION_RUNS for m, h in hits.items()}
    assert min(coverage.values()) >= 0.92, coverage


def test_variance_ratios_is_variance_ratio_per_window() -> None:
    """The shared-gather form returns, per window, exactly the single-window bound."""
    order = hr.day_order(200, 300)
    y = np.random.default_rng(4).normal(size=200)
    y[[3, 50]] = np.nan
    both = hr.variance_ratios(y, order, (7, 14))
    for m in (7, 14):
        assert both[m] == hr.variance_ratio(y, order, m)


def test_a_series_panel_is_the_panel_of_that_series_alone() -> None:
    """Centring is per (series, quantity), so ETH's panel within the pooled events equals the
    panel of ETH's events alone; and a block no event reaches is NaN, never 0."""
    obs = synth(5)
    eth = [o for o in obs if o.series == "KXETH"]
    for block_h in (1, 6, 24):
        mixed = hr.panel(obs, block_h, series="KXETH")
        alone = hr.panel(eth, block_h)
        for q in hr.QUANTITIES:
            np.testing.assert_array_equal(mixed.x[q], alone.x[q])
    hourly = hr.panel(obs, 1)
    assert np.isnan(hourly.x["z"][:, 17]).all()  # the 17:00 slot has no event
    assert not np.isnan(hourly.x["z"][:, 16]).any()

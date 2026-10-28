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


def within(r: dict[str, object]) -> int | None:
    """The L the within-day gates alone would certify (monotone), whatever the cross-day
    gate said."""
    by_l = r["by_l"]
    assert isinstance(by_l, dict)
    return hr.choose_l({int(k): v["passes"] for k, v in by_l.items()})


def first_passing(r: dict[str, object]) -> int | None:
    """The smallest L whose OWN within-day verdict passes. The 400-day panels below are too
    short for the cross-day statistics (L=24's lag-1 is one), so they pin the per-L gates;
    monotonicity is pinned by ``choose_l`` and the 3000-day control."""
    by_l = r["by_l"]
    assert isinstance(by_l, dict)
    return next((int(k) for k, v in by_l.items() if v["passes"]), None)


# ── the cross-day gate (tau's #2739 review) ─────────────────────────────────────────────
# Both sides at ONE span: 3000 days, where the i.i.d. control passes, so a refusal of the probe
# is the gate SEEING the regime, not the gate lacking the days to certify anything.

CROSS_DAYS = 3000


def test_the_iid_control_certifies_l2() -> None:
    r = hr.measure(day_regime(CROSS_DAYS, phi=0.0, sigma=0.0, seed=100), n_boot=N_BOOT)
    assert (r["status"], r["l_star"], r["certified"]) == (hr.STATUS_CERTIFIED, 2, True)
    assert r["cross_day"]["passes"]


@pytest.mark.parametrize("seed", [1, 2])
def test_a_day_level_regime_is_uncertified_cross_day_with_no_fallback(seed: int) -> None:
    """tau's probe: phi 0.99, sigma 0.005. The old rule certified L=2 with the true variance
    of the mean ~10x the naive one; now NO L certifies, 24 included."""
    r = hr.measure(day_regime(CROSS_DAYS, phi=0.99, sigma=0.005, seed=seed), n_boot=N_BOOT)
    assert (r["status"], r["l_star"], r["certified"]) == (hr.STATUS_CROSS_DAY, None, False)
    z = r["cross_day"]["quantities"]["z"]
    assert not z["passes"] and z["vr"]["upper"] > hr.VR_BOUND
    assert all(r["cross_day"]["quantities"][q]["passes"] for q in hr.QUANTITIES if q != "z")
    assert within(r) is not None  # the within-day gates alone would have certified an L


def test_a_cross_day_lag_alone_refuses() -> None:
    """Day sums correlated at lag 7 only (a weekly echo): VR(7) and lags 1..6 see little,
    the lag-7 bound refuses."""
    rng = np.random.default_rng(9)
    y = rng.normal(size=CROSS_DAYS)
    y[7:] += 0.5 * y[:-7]
    order = hr.day_order(CROSS_DAYS, N_BOOT)
    gate = hr.cross_day(y, order)
    assert not gate["passes"]
    assert gate["acf"]["7"]["upper"] > hr.ACF_BOUND
    assert all(gate["acf"][str(k)]["upper"] <= hr.ACF_BOUND for k in range(1, 7))


def test_the_cross_day_bounds_pin_both_sides() -> None:
    rng = np.random.default_rng(11)
    order = hr.day_order(CROSS_DAYS, N_BOOT)
    gate = hr.cross_day(rng.normal(size=CROSS_DAYS), order)
    assert gate["passes"]
    assert gate["vr"]["upper"] <= hr.VR_BOUND
    assert max(v["upper"] for v in gate["acf"].values()) <= hr.ACF_BOUND


def test_the_variance_ratio_reads_a_known_series() -> None:
    order = hr.day_order(9, 5)
    y = np.array([1.0, -1, 1, -1, 1, -1, 1, -1, 1])  # alternating: 7-day sums are +-1
    vr = hr.variance_ratio(y, order)
    var_w = np.var([1.0, -1, 1], ddof=1)
    assert vr.point == pytest.approx(var_w / (7 * np.var(y, ddof=1))) and vr.n == 3
    y[4] = np.nan  # every window touching day 4 is dropped
    assert hr.variance_ratio(y, order).n == 0


def test_the_moving_block_bootstrap_keeps_runs_of_days() -> None:
    order = hr.day_order(100, 20, block=hr.MBB_BLOCK_DAYS)
    assert (order[0] == np.arange(100)).all() and order.shape == (21, 100)
    steps = np.diff(order[1:], axis=1) % 100
    assert (steps[:, : hr.MBB_BLOCK_DAYS - 1] == 1).all()  # the first run is consecutive
    assert (hr.day_counts(order).sum(axis=1) == 100).all()
    assert hr.MBB_BLOCK_DAYS >= 7


# ── monotonicity ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("passes", "l_star"),
    [
        ({2: True, 3: True, 4: True, 6: True, 8: True, 12: True, 24: True}, 2),
        # tau's reproduction: 2/3/8 pass, 4/6/12/24 fail -> nothing certifies
        ({2: True, 3: True, 4: False, 6: False, 8: True, 12: False, 24: False}, None),
        ({2: True, 3: False, 4: True, 6: True, 8: True, 12: True, 24: True}, 4),
        ({2: True, 3: True, 4: True, 6: True, 8: True, 12: True, 24: False}, None),
        ({2: False, 3: False, 4: False, 6: False, 8: False, 12: False, 24: True}, 24),
        ({2: True, 3: True, 4: True, 6: True, 8: True, 12: True}, None),  # 24 missing
    ],
)
def test_a_fine_l_certifies_only_with_every_coarser_l(
    passes: dict[int, bool], l_star: int | None
) -> None:
    assert hr.choose_l(passes) == l_star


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
    assert a["rule"]["vr_bound"] == 1.2 and a["rule"]["acf_bound"] == 0.10
    assert a["rule"]["acf_lags"] == [1, 2, 3, 4, 5, 6, 7] and a["rule"]["vr_window"] == 7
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

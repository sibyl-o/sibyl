"""Bar v4's coverage simulations (build item 4, CONTROL 4), at a small rep count.

The full runs are ``research/weather_venue_bar_v4/coverage_sim.py``. These pin the
generator's zero EV, its shape, and the amendment's motivating case: a zero-edge
favourite buyer with 10 trades in 150 events passes the bootstrap-t far above α, because
most samples draw no loss, and the range bound stops it.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

from sibyl.research import weather_venue_sim as sim
from sibyl.research.weather_venue_bounds import dates_needed
from sibyl.research.weather_venue_spec import VENUE_PNL_GATE_V1 as SPEC

_REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("trader", sorted(sim.TRADERS))
def test_the_traders_are_zero_ev(trader):
    price, fee = sim.TRADERS[trader]
    from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

    assert fee == kalshi_fee_cents(price, 1)
    p = (price + fee) / 100
    win, loss = 100 - price - fee, -price - fee
    assert p * win + (1 - p) * loss == pytest.approx(0.0, abs=1e-12)


@pytest.mark.parametrize("dependence", ["iid", "clustered", "ar1"])
def test_draw_places_one_event_per_city_per_date(dependence):
    d = sim.SimDesign(40, 150, 20, "favourite", dependence, ar1=0.5)
    dates, cities, g, traded = sim.draw(d, np.random.default_rng(3))
    assert len(set(zip(dates.tolist(), cities.tolist(), strict=True))) == 150
    assert int(traded.sum()) == 20 and set(g[~traded].tolist()) == {0}
    assert set(g[traded].tolist()) <= {6, -94}
    assert np.bincount(dates, minlength=40).max() <= 5


def test_the_marginal_win_rate_is_the_break_even_under_ar1():
    """The copula keeps the marginal at the break-even (zero EV) under dependence. A
    moderate design, so the check's own sampling error is small (about 0.002 here)."""
    d = sim.SimDesign(2000, 10_000, 10_000, "longshot", "ar1", within_corr=0.3, ar1=0.5)
    rng = np.random.default_rng(5)
    wins = n = 0
    for _ in range(5):
        _, _, g, _ = sim.draw(d, rng)
        wins += int((g > 0).sum())
        n += g.shape[0]
    assert wins / n == pytest.approx(0.08, abs=0.01)


def test_control4_the_range_bound_stops_the_rare_favourite_buyer():
    """At the floors (40 dates, 150 events) with 10 trades: the bootstrap-t alone passes
    in about half of the looks (the amendment's 0.551 on its own simulation), the range
    bound in none, and so neither the conjunction nor the full rule ever passes."""
    r = sim.simulate(sim.SimDesign(40, 150, 10, "favourite", "iid"), reps=60, seed=1, n_boot=400)
    assert r.pass_t >= 0.3
    assert r.pass_eb == 0.0 and r.pass_both == 0.0 and r.pass_full == 0.0
    assert [cap for cap, _ in r.pass_full_by_cap] == list(sim.RHO1_CANDIDATES)
    assert all(rate <= r.pass_full for _, rate in r.pass_full_by_cap)


def test_control4_grid_covers_the_amendments_points():
    fire = dates_needed(sim.PLANNING_DESIGN_DELTA_CENTS, SPEC.k_cum_start, SPEC)
    assert fire == 144
    grid = sim.control4_designs(fire)
    assert {(d.n_dates, d.n_events) for d in grid} == {(40, 150), (90, 450), (144, 600)}
    assert {d.n_trades for d in grid} == {10, 20, 50, 100, 150}
    assert {d.dependence for d in grid} == {"iid", "clustered", "ar1"}
    assert {d.trader for d in grid} == {"favourite", "longshot"}
    assert len(grid) == 3 * 2 * 5 * 3


def test_the_research_script_runs():
    spec = importlib.util.spec_from_file_location(
        "coverage_sim", _REPO / "research" / "weather_venue_bar_v4" / "coverage_sim.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main(["--reps", "1", "--n-boot", "20", "--part", "lag1"]) == 0

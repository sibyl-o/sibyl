"""Tests for sibyl.trading.futures.mop_signal — Moskowitz-Ooi-Pedersen
multi-horizon TSMOM compute (FU1 PR-3 substrate)."""

from __future__ import annotations

import math

import pytest

from sibyl.trading.futures.mop_signal import (
    HORIZONS,
    MopSignal,
    _annualized_vol,
    _daily_returns,
    _signed_return_over,
    compute_horizon_signal,
    compute_mop_signal,
)

# ── helper: build synthetic price series with known drift+vol ────────


def _series(n: int, drift_per_day: float, vol_per_day: float, seed: int = 42):
    """Deterministic random-walk price series."""
    import random

    rng = random.Random(seed)
    prices = [100.0]
    for _ in range(n - 1):
        shock = rng.gauss(0, vol_per_day)
        ret = drift_per_day + shock
        prices.append(prices[-1] * (1 + ret))
    return prices


# ── _annualized_vol: tiny standalone helper ──────────────────────────


def test_annualized_vol_constant_series_zero():
    assert _annualized_vol([0.01, 0.01, 0.01, 0.01]) == 0.0


def test_annualized_vol_single_observation_zero():
    assert _annualized_vol([0.01]) == 0.0


def test_annualized_vol_known_value():
    # Daily-return std of 0.01 → annualized ≈ 0.01 * sqrt(252) ≈ 0.1587
    rets = [0.01, -0.01, 0.01, -0.01, 0.01, -0.01, 0.01, -0.01]
    val = _annualized_vol(rets)
    # std of {±0.01} = 0.01069 (n-1 denominator) → annualized ≈ 0.170
    assert val == pytest.approx(0.01 * math.sqrt(252) * math.sqrt(8.0 / 7.0), abs=0.001)


# ── _signed_return_over: clean math ──────────────────────────────────


def test_signed_return_basic():
    prices = [100, 105, 110, 121]
    # 21d lookback: insufficient data → 0
    assert _signed_return_over(prices, 21) == 0.0
    # 3d lookback: (121 - 100) / 100 = 0.21
    assert _signed_return_over(prices, 3) == pytest.approx(0.21)


def test_signed_return_negative_start_protected():
    """Defensive: degenerate prices ≤ 0 return 0 not divide-by-zero."""
    assert _signed_return_over([0, 100, 110], 2) == 0.0
    assert _signed_return_over([-50, 100, 110], 2) == 0.0


# ── compute_horizon_signal: sign + magnitude sanity ──────────────────


def test_horizon_signal_uptrend_positive():
    # Steady uptrend → positive strength
    prices = _series(300, drift_per_day=0.001, vol_per_day=0.005)
    sig = compute_horizon_signal(prices, lookback_days=63)
    assert sig.lookback_days == 63
    assert sig.signed_return > 0
    assert sig.strength > 0


def test_horizon_signal_downtrend_negative():
    prices = _series(300, drift_per_day=-0.001, vol_per_day=0.005)
    sig = compute_horizon_signal(prices, lookback_days=63)
    assert sig.signed_return < 0
    assert sig.strength < 0


def test_horizon_signal_insufficient_data_zero_strength():
    """Series shorter than lookback → strength=0, no raise."""
    prices = [100, 101, 102]  # 3 obs, lookback=21
    sig = compute_horizon_signal(prices, lookback_days=21)
    assert sig.signed_return == 0.0
    assert sig.strength == 0.0


def test_horizon_signal_zero_vol_zero_strength():
    """Constant series → realized_vol=0 → strength=0 (not NaN/inf)."""
    prices = [100.0] * 100
    sig = compute_horizon_signal(prices, lookback_days=21)
    assert sig.realized_vol == 0.0
    assert sig.strength == 0.0


def test_horizon_signal_higher_vol_lower_strength():
    """Same drift, doubled vol → strength scales inversely."""
    low_vol = _series(300, drift_per_day=0.001, vol_per_day=0.005, seed=7)
    high_vol = _series(300, drift_per_day=0.001, vol_per_day=0.010, seed=7)
    s_low = compute_horizon_signal(low_vol, lookback_days=63)
    s_high = compute_horizon_signal(high_vol, lookback_days=63)
    # signed_return is similar (same drift); vol is ~2x → strength ~half
    assert abs(s_high.strength) < abs(s_low.strength)


# ── compute_mop_signal: blend + invariants ───────────────────────────


def test_mop_signal_shape_default_horizons():
    prices = _series(500, drift_per_day=0.001, vol_per_day=0.01)
    mop = compute_mop_signal("ES", prices)
    assert isinstance(mop, MopSignal)
    assert mop.family == "ES"
    assert len(mop.per_horizon) == len(HORIZONS)
    assert mop.n_observations == 500
    # Each horizon present in declared order
    assert tuple(h.lookback_days for h in mop.per_horizon) == HORIZONS


def test_mop_signal_blended_is_mean_of_per_horizon():
    prices = _series(500, drift_per_day=0.001, vol_per_day=0.01)
    mop = compute_mop_signal("ES", prices)
    expected = sum(h.strength for h in mop.per_horizon) / len(mop.per_horizon)
    assert mop.blended_strength == pytest.approx(expected)


def test_mop_signal_uptrend_positive_blend():
    prices = _series(500, drift_per_day=0.001, vol_per_day=0.005)
    mop = compute_mop_signal("ES", prices)
    assert mop.blended_strength > 0


def test_mop_signal_downtrend_negative_blend():
    prices = _series(500, drift_per_day=-0.001, vol_per_day=0.005)
    mop = compute_mop_signal("ES", prices)
    assert mop.blended_strength < 0


def test_mop_signal_custom_horizons():
    prices = _series(200, drift_per_day=0.001, vol_per_day=0.01)
    custom = (10, 30, 90)
    mop = compute_mop_signal("ES", prices, horizons=custom)
    assert tuple(h.lookback_days for h in mop.per_horizon) == custom


def test_mop_signal_short_series_long_horizon_zero():
    """Series too short for the 252d horizon: that horizon → 0,
    shorter horizons can still produce signal."""
    prices = _series(100, drift_per_day=0.001, vol_per_day=0.005)
    mop = compute_mop_signal("ES", prices)
    long = mop.per_horizon[-1]  # 252d
    assert long.lookback_days == 252
    assert long.strength == 0.0
    # Shorter horizons should still produce non-zero on this uptrend
    short = mop.per_horizon[0]  # 21d
    assert short.lookback_days == 21
    assert short.strength != 0.0


def test_mop_signal_empty_horizons():
    """Defensive: empty horizon list → blended_strength=0."""
    mop = compute_mop_signal("ES", [100.0] * 100, horizons=())
    assert mop.per_horizon == ()
    assert mop.blended_strength == 0.0


def test_mop_signal_frozen():
    mop = compute_mop_signal("ES", _series(300, 0.001, 0.005))
    with pytest.raises(Exception):
        mop.blended_strength = 0.0  # type: ignore[misc]


def test_horizon_signal_frozen():
    sig = compute_horizon_signal(_series(100, 0.001, 0.005), lookback_days=21)
    with pytest.raises(Exception):
        sig.strength = 0.0  # type: ignore[misc]


def test_horizons_constant_matches_mop_paper():
    """Sanity-check the canonical triple. Cliff Asness + AQR replications
    use 21/63/252 trading-day mapping of the 1m/3m/12m calendar windows."""
    assert HORIZONS == (21, 63, 252)


# ── _daily_returns: degenerate inputs guarded ────────────────────────


def test_daily_returns_skips_zero_prev():
    rets = _daily_returns([0, 100, 110])
    # First pair (0, 100) dropped; second pair (100, 110) → 0.1
    assert rets == [pytest.approx(0.1)]


def test_daily_returns_empty_on_singleton():
    assert _daily_returns([100]) == []
    assert _daily_returns([]) == []

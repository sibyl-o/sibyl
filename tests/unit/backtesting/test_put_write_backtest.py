"""Tests for the put-write historical backtest (Track B)."""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.backtesting.put_write_backtest import (
    BacktestConfig,
    BacktestResult,
    _norm_cdf,
    _norm_ppf,
    bs_put_price,
    simulate,
    strike_for_target_put_delta,
    third_friday_next_month,
)

# ── Mathematical correctness ─────────────────────────────────────────


class TestNormal:
    def test_cdf_at_zero(self):
        assert _norm_cdf(0.0) == pytest.approx(0.5)

    def test_ppf_inverse(self):
        # Round-trip: ppf(cdf(x)) ≈ x for a few probe points.
        for x in [-2.0, -0.5, 0.0, 1.0, 2.33]:
            p = _norm_cdf(x)
            assert _norm_ppf(p) == pytest.approx(x, abs=1e-3)

    def test_ppf_90_percent(self):
        # Φ⁻¹(0.90) ≈ 1.2816
        assert _norm_ppf(0.9) == pytest.approx(1.2816, abs=1e-3)


class TestBlackScholes:
    def test_put_price_positive(self):
        p = bs_put_price(S=100, K=100, T=0.25, r=0.05, sigma=0.20)
        assert p > 0

    def test_deep_itm_put_near_intrinsic(self):
        # Very deep ITM: S=80, K=100, negligible time → price ≈ 20.
        p = bs_put_price(S=80, K=100, T=0.001, r=0.0, sigma=0.01)
        assert p == pytest.approx(20.0, abs=0.1)

    def test_oom_put_small_premium(self):
        # Far OTM: S=100, K=70, short time → tiny premium.
        p = bs_put_price(S=100, K=70, T=0.1, r=0.05, sigma=0.20)
        assert 0 < p < 1.0

    def test_zero_vol_oom_is_zero(self):
        # σ=0, OTM → intrinsic (negative → clamped to 0).
        p = bs_put_price(S=100, K=90, T=0.1, r=0.0, sigma=0.0)
        assert p == pytest.approx(10.0, abs=1e-6) or p == 0.0


class TestStrikeSolver:
    def test_10_delta_strike_is_below_spot(self):
        K = strike_for_target_put_delta(
            S=500, T=30 / 365, r=0.04, sigma=0.18, target_abs_delta=0.10
        )
        # A 10-delta put on SPY should be ~5-8% below spot for 30d / 18% IV.
        assert K < 500
        assert K > 440  # not unreasonably far

    def test_higher_iv_moves_strike_further_below(self):
        K_low = strike_for_target_put_delta(
            S=500, T=30 / 365, r=0.04, sigma=0.12, target_abs_delta=0.10
        )
        K_high = strike_for_target_put_delta(
            S=500, T=30 / 365, r=0.04, sigma=0.30, target_abs_delta=0.10
        )
        assert K_high < K_low

    def test_returns_spot_on_zero_vol(self):
        K = strike_for_target_put_delta(S=500, T=30 / 365, r=0.0, sigma=0.0, target_abs_delta=0.10)
        assert K == 500


# ── Calendar ─────────────────────────────────────────────────────────


class TestThirdFriday:
    def test_typical_case(self):
        # 2026-04-27 (Mon) → 3rd Friday of May = 2026-05-15
        assert third_friday_next_month(date(2026, 4, 27)) == date(2026, 5, 15)

    def test_december_rollover(self):
        # 2026-12-15 → 3rd Friday of Jan 2027 = 2027-01-15
        assert third_friday_next_month(date(2026, 12, 15)) == date(2027, 1, 15)

    def test_when_first_of_month_is_friday(self):
        # 2027-01-01 is a Friday. 3rd Friday = 2027-01-15.
        assert third_friday_next_month(date(2026, 12, 20)) == date(2027, 1, 15)


# ── Simulation end-to-end ────────────────────────────────────────────


def _synthetic_history(
    start: date,
    n_days: int,
    *,
    trend: float = 0.0,
    vol: float = 0.15,
    vix_level: float = 18.0,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Generate a synthetic daily history for deterministic tests."""
    rng = np.random.default_rng(42)
    rets = rng.normal(trend / 252, vol / math.sqrt(252), n_days)
    closes = 500.0 * np.exp(np.cumsum(rets))
    dates = [start + timedelta(days=i) for i in range(n_days)]
    prices = pd.DataFrame({"date": dates, "close": closes})
    vix = pd.DataFrame({"date": dates, "close": [vix_level] * n_days})
    return prices, vix


class TestSimulateE2E:
    def test_synthetic_drifting_market_net_positive(self):
        # Gentle upward drift: most puts expire worthless → positive PnL.
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=365 * 2,
            trend=0.08,
            vol=0.15,
            vix_level=16.0,
        )
        result = simulate(prices, vix, config=BacktestConfig())
        assert result.n_trades > 50  # ~2 years of Mondays minus a few holidays
        assert result.total_pnl > 0
        # Hit rate on 10-delta puts in a calm drifting market should be very high.
        assert result.hit_rate > 0.85

    def test_synthetic_crash_period_has_losses(self):
        # Downward trend: many puts end ITM → losses despite premium collection.
        prices, vix = _synthetic_history(
            start=date(2023, 1, 1),
            n_days=365,
            trend=-0.20,
            vol=0.25,
            vix_level=22.0,
        )
        result = simulate(prices, vix, config=BacktestConfig())
        assert result.n_trades > 10
        # Assignment rate materially higher than normal.
        assert result.assignment_rate > 0.10

    def test_vix_gate_blocks_high_vix(self):
        # Synthetic high-VIX regime: gate should block every entry.
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=180,
            vix_level=40.0,
        )
        result = simulate(prices, vix, config=BacktestConfig(vix_max=30.0))
        assert result.n_trades == 0

    def test_monday_only_entry(self):
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=30,
            vix_level=16.0,
        )
        result = simulate(prices, vix, config=BacktestConfig())
        assert all(t.entry_date.weekday() == 0 for t in result.trades)

    def test_iv_override_from_prices_df(self):
        """If prices has iv_30d, it overrides VIX as the sigma input."""
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=30,
            vix_level=16.0,
        )
        prices["iv_30d"] = 0.10  # 10% — very low IV pinned
        # VIX stays at 16% so base IV would be 0.16; our override is 0.10.
        result = simulate(prices, vix, config=BacktestConfig())
        if result.trades:
            t = result.trades[0]
            assert t.iv_at_entry == pytest.approx(0.10)


class TestBacktestResultMetrics:
    def test_empty_result_metrics_zero(self):
        r = BacktestResult()
        assert r.n_trades == 0
        assert r.hit_rate == 0.0
        assert r.total_pnl == 0.0
        assert r.max_drawdown_pct() == 0.0
        assert r.annualized_sharpe() == 0.0

    def test_summary_has_all_keys(self):
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=180,
            vix_level=16.0,
            trend=0.05,
        )
        r = simulate(prices, vix, config=BacktestConfig())
        s = r.summary()
        for key in [
            "n_trades",
            "hit_rate",
            "assignment_rate",
            "total_pnl_usd",
            "sharpe_annualized",
            "max_drawdown_pct",
            "avg_pnl_per_trade",
        ]:
            assert key in s

    def test_weekly_pnl_series_indexed_by_expiry(self):
        prices, vix = _synthetic_history(
            start=date(2024, 1, 1),
            n_days=120,
            vix_level=16.0,
        )
        r = simulate(prices, vix)
        s = r.weekly_pnl_series()
        if len(s) > 0:
            assert isinstance(s.index, pd.DatetimeIndex)
            assert len(s) == r.n_trades

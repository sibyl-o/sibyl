"""Tests for BuyDipAnalyzer (negative research result documentation)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.equities.buy_dip_analysis import (
    BuyDipAnalyzer,
    BuyDipConfig,
    BuyDipResult,
)


# ---------------------------------------------------------------------------
# TestConfig
# ---------------------------------------------------------------------------
class TestConfig:
    def test_defaults(self):
        cfg = BuyDipConfig()
        assert cfg.dip_threshold_pct == -5.0
        assert cfg.holding_periods == (5, 10, 21, 63)
        assert cfg.lookback_window == 21
        assert cfg.initial_capital == 10_000.0

    def test_custom(self):
        cfg = BuyDipConfig(
            dip_threshold_pct=-10.0,
            holding_periods=(1, 5),
            lookback_window=10,
            initial_capital=50_000.0,
        )
        assert cfg.dip_threshold_pct == -10.0
        assert cfg.holding_periods == (1, 5)
        assert cfg.lookback_window == 10
        assert cfg.initial_capital == 50_000.0

    def test_frozen(self):
        cfg = BuyDipConfig()
        with pytest.raises(AttributeError):
            cfg.dip_threshold_pct = -3.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# TestResult
# ---------------------------------------------------------------------------
class TestResult:
    def test_creation(self):
        r = BuyDipResult(
            strategy_return=0.02,
            benchmark_return=0.05,
            alpha=-0.03,
            win_rate=0.4,
            n_dips=12,
            avg_dip_return={5: 0.01, 10: 0.015},
            max_drawdown=0.12,
        )
        assert r.is_negative_result is True
        assert r.alpha == pytest.approx(-0.03)

    def test_mutable(self):
        r = BuyDipResult(
            strategy_return=0.0,
            benchmark_return=0.0,
            alpha=0.0,
            win_rate=0.0,
            n_dips=0,
        )
        r.n_dips = 5
        assert r.n_dips == 5


# ---------------------------------------------------------------------------
# TestAnalyze
# ---------------------------------------------------------------------------
class TestAnalyze:
    def test_trending_up_no_dips(self):
        """Steadily rising prices produce zero dip events."""
        prices = np.linspace(100, 200, 100)
        analyzer = BuyDipAnalyzer()
        result = analyzer.analyze(prices)
        assert result.n_dips == 0
        assert result.benchmark_return > 0

    def test_trending_down_many_dips(self):
        """Prices falling from 100 to 50 produce many dip events."""
        prices = np.linspace(100, 50, 200)
        analyzer = BuyDipAnalyzer(BuyDipConfig(dip_threshold_pct=-5.0))
        result = analyzer.analyze(prices)
        assert result.n_dips > 0
        assert result.benchmark_return < 0

    def test_volatile_some_dips(self):
        """A volatile series with periodic dips."""
        rng = np.random.default_rng(42)
        prices = 100.0 + np.cumsum(rng.normal(0, 2, 300))
        prices = np.maximum(prices, 1.0)  # keep positive
        analyzer = BuyDipAnalyzer()
        result = analyzer.analyze(prices)
        assert result.n_dips >= 0
        assert isinstance(result.alpha, float)
        assert result.is_negative_result is True


# ---------------------------------------------------------------------------
# TestDetectDips
# ---------------------------------------------------------------------------
class TestDetectDips:
    def test_clear_dip(self):
        """A single 10% drop is detected with a -5% threshold."""
        prices = np.array([100.0] * 10 + [89.0] + [100.0] * 10)
        analyzer = BuyDipAnalyzer(BuyDipConfig(dip_threshold_pct=-5.0, lookback_window=10))
        dips = analyzer.detect_dips(prices)
        assert 10 in dips

    def test_no_dip(self):
        """Steadily rising series has no dips."""
        prices = np.linspace(100, 150, 50)
        analyzer = BuyDipAnalyzer()
        dips = analyzer.detect_dips(prices)
        assert len(dips) == 0

    def test_multiple_dips(self):
        """Two separate dip events are both detected."""
        prices = np.array(
            [100.0] * 10 + [90.0] + [100.0] * 20 + [90.0] + [100.0] * 10
        )
        analyzer = BuyDipAnalyzer(BuyDipConfig(dip_threshold_pct=-5.0, lookback_window=10))
        dips = analyzer.detect_dips(prices)
        assert len(dips) >= 2

    def test_boundary_at_threshold(self):
        """Price decline exactly at threshold is detected (<=)."""
        prices = np.array([100.0] * 10 + [95.0])
        analyzer = BuyDipAnalyzer(BuyDipConfig(dip_threshold_pct=-5.0, lookback_window=10))
        dips = analyzer.detect_dips(prices)
        assert 10 in dips


# ---------------------------------------------------------------------------
# TestComputeDipReturns
# ---------------------------------------------------------------------------
class TestComputeDipReturns:
    def test_positive_after_dip(self):
        """Price recovers after dip → positive returns."""
        prices = np.array([100.0] * 5 + [90.0] + [95.0, 97.0, 99.0, 100.0, 102.0])
        analyzer = BuyDipAnalyzer(BuyDipConfig(holding_periods=(1, 3, 5)))
        result = analyzer.compute_dip_returns(prices, [5])
        assert result[1][0] > 0  # 95/90 - 1 > 0
        assert result[3][0] > 0  # 99/90 - 1 > 0
        assert result[5][0] > 0  # 102/90 - 1 > 0

    def test_negative_after_dip(self):
        """Price continues falling after dip → negative returns."""
        prices = np.array([100.0] * 5 + [90.0, 85.0, 80.0, 75.0, 70.0, 65.0])
        analyzer = BuyDipAnalyzer(BuyDipConfig(holding_periods=(1, 3)))
        result = analyzer.compute_dip_returns(prices, [5])
        assert result[1][0] < 0  # 85/90 - 1 < 0
        assert result[3][0] < 0  # 75/90 - 1 < 0

    def test_at_end_of_series(self):
        """Dip near end of series — some holding periods have no data."""
        prices = np.array([100.0] * 5 + [90.0, 92.0])
        analyzer = BuyDipAnalyzer(BuyDipConfig(holding_periods=(1, 5)))
        result = analyzer.compute_dip_returns(prices, [5])
        assert len(result[1]) == 1  # exit at index 6
        assert len(result[5]) == 0  # exit at index 10 doesn't exist


# ---------------------------------------------------------------------------
# TestComputeBenchmark
# ---------------------------------------------------------------------------
class TestComputeBenchmark:
    def test_positive(self):
        prices = np.array([100.0, 110.0, 120.0])
        assert BuyDipAnalyzer().compute_benchmark(prices) == pytest.approx(0.2)

    def test_negative(self):
        prices = np.array([100.0, 90.0, 80.0])
        assert BuyDipAnalyzer().compute_benchmark(prices) == pytest.approx(-0.2)

    def test_flat(self):
        prices = np.array([100.0, 100.0, 100.0])
        assert BuyDipAnalyzer().compute_benchmark(prices) == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestDrawdown
# ---------------------------------------------------------------------------
class TestDrawdown:
    def test_known_drawdown(self):
        """100 → 80 → 100 gives 20% max drawdown."""
        prices = np.array([100.0, 90.0, 80.0, 90.0, 100.0])
        analyzer = BuyDipAnalyzer()
        dd = analyzer._compute_drawdown(prices)
        assert dd == pytest.approx(0.2)

    def test_no_drawdown(self):
        """Monotonically increasing prices have zero drawdown."""
        prices = np.linspace(100, 200, 50)
        analyzer = BuyDipAnalyzer()
        dd = analyzer._compute_drawdown(prices)
        assert dd == pytest.approx(0.0)


# ---------------------------------------------------------------------------
# TestEdgeCases
# ---------------------------------------------------------------------------
class TestEdgeCases:
    def test_short_series(self):
        """Single-element series returns zero-valued result."""
        prices = np.array([100.0])
        result = BuyDipAnalyzer().analyze(prices)
        assert result.n_dips == 0
        assert result.strategy_return == 0.0
        assert result.benchmark_return == 0.0

    def test_constant_price(self):
        """Constant price: no dips, zero return."""
        prices = np.full(50, 100.0)
        result = BuyDipAnalyzer().analyze(prices)
        assert result.n_dips == 0
        assert result.benchmark_return == pytest.approx(0.0)

    def test_single_day(self):
        """Two-element series with no dip."""
        prices = np.array([100.0, 100.0])
        result = BuyDipAnalyzer().analyze(prices)
        assert result.n_dips == 0

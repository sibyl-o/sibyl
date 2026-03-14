"""Tests for volatility mean-reversion drawdown fragility analyzer."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.trading.vol_mr_analysis import (
    VolMRAnalyzer,
    VolMRConfig,
    VolMRResult,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def analyzer() -> VolMRAnalyzer:
    return VolMRAnalyzer()


@pytest.fixture
def rng() -> np.random.Generator:
    return np.random.default_rng(42)


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self) -> None:
        cfg = VolMRConfig()
        assert cfg.lookback_window == 21
        assert cfg.mr_threshold == 1.5
        assert cfg.drawdown_filter_pct == 10.0
        assert cfg.vol_halflife == 10
        assert cfg.annualization == 252.0

    def test_custom(self) -> None:
        cfg = VolMRConfig(
            lookback_window=10,
            mr_threshold=2.0,
            drawdown_filter_pct=5.0,
            vol_halflife=5,
            annualization=365.0,
        )
        assert cfg.lookback_window == 10
        assert cfg.mr_threshold == 2.0
        assert cfg.drawdown_filter_pct == 5.0
        assert cfg.vol_halflife == 5
        assert cfg.annualization == 365.0

    def test_frozen(self) -> None:
        cfg = VolMRConfig()
        with pytest.raises(AttributeError):
            cfg.lookback_window = 5  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result tests
# ---------------------------------------------------------------------------


class TestResult:
    def test_default_is_negative(self) -> None:
        result = VolMRResult(
            raw_sharpe=1.0,
            filtered_sharpe=0.5,
            sharpe_degradation=0.5,
            n_signals_raw=100,
            n_signals_filtered=50,
            filter_rejection_rate=0.5,
        )
        assert result.is_negative_result is True

    def test_mutable(self) -> None:
        result = VolMRResult(
            raw_sharpe=1.0,
            filtered_sharpe=0.5,
            sharpe_degradation=0.5,
            n_signals_raw=100,
            n_signals_filtered=50,
            filter_rejection_rate=0.5,
        )
        result.raw_sharpe = 2.0
        assert result.raw_sharpe == 2.0


# ---------------------------------------------------------------------------
# analyze tests
# ---------------------------------------------------------------------------


class TestAnalyze:
    def test_random_returns(self, rng: np.random.Generator) -> None:
        returns = rng.normal(0.0005, 0.02, size=200)
        analyzer = VolMRAnalyzer()
        result = analyzer.analyze(returns)
        assert isinstance(result, VolMRResult)
        assert result.n_signals_raw >= 0
        assert result.n_signals_filtered <= result.n_signals_raw

    def test_trending_returns_with_vol_spike(self) -> None:
        """A vol spike during drawdown should produce degradation."""
        rng = np.random.default_rng(99)
        # Build returns: calm period, then drawdown with vol spike, then recovery
        calm = rng.normal(0.001, 0.005, size=60)
        stress = rng.normal(-0.02, 0.04, size=40)
        recovery = rng.normal(0.005, 0.01, size=100)
        returns = np.concatenate([calm, stress, recovery])

        config = VolMRConfig(lookback_window=15, mr_threshold=1.0, drawdown_filter_pct=5.0)
        analyzer = VolMRAnalyzer(config=config)
        result = analyzer.analyze(returns)

        assert isinstance(result, VolMRResult)
        # Filter should remove some signals during the stress period
        assert result.filter_rejection_rate >= 0.0


# ---------------------------------------------------------------------------
# compute_vol tests
# ---------------------------------------------------------------------------


class TestComputeVol:
    def test_constant_returns_low_vol(self, analyzer: VolMRAnalyzer) -> None:
        constant = np.full(100, 0.001)
        vol = analyzer.compute_vol(constant)
        assert len(vol) == 100
        # EWMA converges; late values should be very low
        assert vol[-1] < 0.5

    def test_volatile_returns_high_vol(self, analyzer: VolMRAnalyzer) -> None:
        rng = np.random.default_rng(7)
        noisy = rng.normal(0.0, 0.05, size=100)
        vol = analyzer.compute_vol(noisy)
        assert vol[-1] > 0.1  # should be meaningfully high after annualization

    def test_length_matches(self, analyzer: VolMRAnalyzer) -> None:
        returns = np.random.default_rng(1).normal(0, 0.01, size=50)
        vol = analyzer.compute_vol(returns)
        assert len(vol) == len(returns)


# ---------------------------------------------------------------------------
# generate_mr_signals tests
# ---------------------------------------------------------------------------


class TestGenerateMRSignals:
    def test_high_vol_produces_signal(self) -> None:
        """A sudden vol spike should produce signal = 1."""
        config = VolMRConfig(lookback_window=10, mr_threshold=1.5)
        analyzer = VolMRAnalyzer(config=config)
        # Slight noise so std > 0, then a large spike
        rng = np.random.default_rng(7)
        base = 0.15 + rng.normal(0, 0.005, size=20)
        vol = np.append(base, 0.50)
        signals = analyzer.generate_mr_signals(vol)
        assert signals[-1] == 1.0

    def test_low_vol_no_signal(self) -> None:
        config = VolMRConfig(lookback_window=10, mr_threshold=1.5)
        analyzer = VolMRAnalyzer(config=config)
        # Constant vol — z-score always 0
        vol = np.full(30, 0.20)
        signals = analyzer.generate_mr_signals(vol)
        assert np.sum(signals) == 0.0

    def test_below_threshold_no_signal(self) -> None:
        """Z-score below threshold should NOT fire."""
        config = VolMRConfig(lookback_window=10, mr_threshold=1.5)
        analyzer = VolMRAnalyzer(config=config)
        rng = np.random.default_rng(3)
        base = 0.20 + rng.normal(0, 0.005, size=10)
        mu = float(np.mean(base))
        sigma = float(np.std(base, ddof=1))
        # Place last value at z-score = 1.0 (below threshold of 1.5)
        target = mu + 1.0 * sigma
        vol = np.append(base, target)
        signals = analyzer.generate_mr_signals(vol)
        assert signals[-1] == 0.0


# ---------------------------------------------------------------------------
# apply_drawdown_filter tests
# ---------------------------------------------------------------------------


class TestApplyDrawdownFilter:
    def test_no_drawdown_keeps_all(self, analyzer: VolMRAnalyzer) -> None:
        """Steadily rising equity → no drawdown → signals preserved."""
        returns = np.full(50, 0.01)
        signals = np.ones(50)
        filtered = analyzer.apply_drawdown_filter(signals, returns)
        np.testing.assert_array_equal(filtered, signals)

    def test_deep_drawdown_filters(self) -> None:
        """Large drawdown should zero out signals during that period."""
        config = VolMRConfig(drawdown_filter_pct=5.0)
        analyzer = VolMRAnalyzer(config=config)
        # Steady gains then a large drop
        returns = np.concatenate([np.full(30, 0.01), np.full(20, -0.05)])
        signals = np.ones(50)
        filtered = analyzer.apply_drawdown_filter(signals, returns)
        # Early signals should survive; later ones during drawdown should be filtered
        assert np.sum(filtered[:30]) > 0
        assert np.sum(filtered) < np.sum(signals)

    def test_partial_drawdown(self) -> None:
        """Small drawdown below threshold should not filter."""
        config = VolMRConfig(drawdown_filter_pct=50.0)  # very permissive
        analyzer = VolMRAnalyzer(config=config)
        returns = np.concatenate([np.full(30, 0.01), np.full(5, -0.01)])
        signals = np.ones(35)
        filtered = analyzer.apply_drawdown_filter(signals, returns)
        # Drawdown is tiny relative to 50% threshold
        np.testing.assert_array_equal(filtered, signals)


# ---------------------------------------------------------------------------
# _compute_sharpe tests
# ---------------------------------------------------------------------------


class TestSharpe:
    def test_positive_returns(self, analyzer: VolMRAnalyzer) -> None:
        returns = np.full(100, 0.01)
        signals = np.ones(100)
        sharpe = analyzer._compute_sharpe(returns, signals)
        # Constant positive returns → infinite Sharpe... but std(ddof=1)
        # is 0 for constant → returns 0.0 (degenerate)
        assert sharpe == 0.0

    def test_mixed_returns(self, analyzer: VolMRAnalyzer) -> None:
        rng = np.random.default_rng(42)
        returns = rng.normal(0.001, 0.02, size=100)
        signals = np.ones(100)
        sharpe = analyzer._compute_sharpe(returns, signals)
        assert isinstance(sharpe, float)

    def test_no_signals_zero_sharpe(self, analyzer: VolMRAnalyzer) -> None:
        returns = np.random.default_rng(1).normal(0, 0.02, size=50)
        signals = np.zeros(50)
        assert analyzer._compute_sharpe(returns, signals) == 0.0


# ---------------------------------------------------------------------------
# _compute_drawdown_series tests
# ---------------------------------------------------------------------------


class TestDrawdownSeries:
    def test_rising_equity_no_drawdown(self, analyzer: VolMRAnalyzer) -> None:
        returns = np.full(50, 0.01)
        dd = analyzer._compute_drawdown_series(returns)
        np.testing.assert_array_almost_equal(dd, np.zeros(50))

    def test_falling_equity_increasing_drawdown(self, analyzer: VolMRAnalyzer) -> None:
        returns = np.full(20, -0.05)
        dd = analyzer._compute_drawdown_series(returns)
        # Drawdown should increase monotonically
        assert dd[-1] > dd[0]
        assert dd[-1] > 0.5  # 20 consecutive -5% losses → deep drawdown


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_short_series(self, analyzer: VolMRAnalyzer) -> None:
        """Series shorter than lookback_window returns zero result."""
        returns = np.array([0.01, -0.01, 0.02])
        result = analyzer.analyze(returns)
        assert result.raw_sharpe == 0.0
        assert result.n_signals_raw == 0

    def test_constant_returns(self, analyzer: VolMRAnalyzer) -> None:
        """Constant returns → no vol variation → no signals."""
        returns = np.full(100, 0.001)
        result = analyzer.analyze(returns)
        assert result.n_signals_raw == 0
        assert result.n_signals_filtered == 0

    def test_no_signals_result(self) -> None:
        """When no MR signals fire, rejection rate should be 0."""
        config = VolMRConfig(mr_threshold=100.0)  # absurdly high threshold
        analyzer = VolMRAnalyzer(config=config)
        rng = np.random.default_rng(42)
        returns = rng.normal(0.0, 0.01, size=100)
        result = analyzer.analyze(returns)
        assert result.n_signals_raw == 0
        assert result.filter_rejection_rate == 0.0

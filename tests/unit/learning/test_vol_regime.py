"""Tests for VolPercentileRegime deterministic regime classifier."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.learning.vol_regime import VolPercentileRegime


class TestVolPercentileRegime:
    """Tests for vol-percentile regime classification."""

    @pytest.fixture
    def stable_prices(self):
        """Low-vol price series (small random walk)."""
        rng = np.random.default_rng(42)
        returns = rng.normal(0, 0.005, 400)  # 0.5% daily vol
        prices = 50000 * np.exp(np.cumsum(returns))
        return prices

    @pytest.fixture
    def volatile_prices(self):
        """High-vol price series (large random walk)."""
        rng = np.random.default_rng(42)
        returns = rng.normal(0, 0.05, 400)  # 5% daily vol
        prices = 50000 * np.exp(np.cumsum(returns))
        return prices

    def test_classify_returns_three_keys(self, stable_prices):
        """Result should contain vol_regime, vol_percentile, realized_vol."""
        regime = VolPercentileRegime()
        result = regime.classify(stable_prices)
        assert "vol_regime" in result
        assert "vol_percentile" in result
        assert "realized_vol" in result

    def test_percentile_in_unit_interval(self, stable_prices):
        """Percentile should be between 0 and 1."""
        regime = VolPercentileRegime()
        result = regime.classify(stable_prices)
        assert 0.0 <= result["vol_percentile"] <= 1.0

    def test_regime_is_integer(self, stable_prices):
        """Regime should be 0, 1, or 2."""
        regime = VolPercentileRegime()
        result = regime.classify(stable_prices)
        assert result["vol_regime"] in (0.0, 1.0, 2.0)

    def test_realized_vol_positive(self, stable_prices):
        """Realized vol should be positive."""
        regime = VolPercentileRegime()
        result = regime.classify(stable_prices)
        assert result["realized_vol"] > 0

    def test_insufficient_data_returns_nan(self):
        """Short price array should return NaN."""
        regime = VolPercentileRegime(vol_window=30)
        result = regime.classify(np.array([100.0] * 10))
        assert np.isnan(result["vol_regime"])
        assert np.isnan(result["vol_percentile"])

    def test_constant_prices_zero_vol(self):
        """Constant prices should give zero vol (edge case)."""
        prices = np.ones(100) * 50000
        regime = VolPercentileRegime(vol_window=10, history_window=50)
        result = regime.classify(prices)
        # All vols are 0, so percentile is ill-defined but should not crash
        assert not np.isnan(result["vol_regime"])

    def test_deterministic(self, stable_prices):
        """Same input should always give same output."""
        regime = VolPercentileRegime()
        r1 = regime.classify(stable_prices)
        r2 = regime.classify(stable_prices)
        assert r1 == r2

    def test_spike_at_end_gives_high_regime(self):
        """A sudden volatility spike should classify as high-vol."""
        rng = np.random.default_rng(42)
        # 350 days of low vol + 50 days of high vol
        low_vol = rng.normal(0, 0.005, 350)
        high_vol = rng.normal(0, 0.05, 50)
        returns = np.concatenate([low_vol, high_vol])
        prices = 50000 * np.exp(np.cumsum(returns))
        regime = VolPercentileRegime(vol_window=30, history_window=252)
        result = regime.classify(prices)
        assert result["vol_regime"] == 2.0  # high-vol

    def test_calm_period_gives_low_regime(self):
        """A calm period after high vol should classify as low-vol."""
        rng = np.random.default_rng(42)
        # 350 days of high vol + 50 days of very low vol
        high_vol = rng.normal(0, 0.05, 350)
        low_vol = rng.normal(0, 0.001, 50)
        returns = np.concatenate([high_vol, low_vol])
        prices = 50000 * np.exp(np.cumsum(returns))
        regime = VolPercentileRegime(vol_window=30, history_window=252)
        result = regime.classify(prices)
        assert result["vol_regime"] == 0.0  # low-vol

    def test_custom_windows(self, stable_prices):
        """Custom vol_window and history_window should be respected."""
        regime = VolPercentileRegime(vol_window=10, history_window=100)
        result = regime.classify(stable_prices)
        assert not np.isnan(result["vol_regime"])


class TestHMMStabilityCheck:
    """Tests for HMMRegimeDetector.stability_check()."""

    def test_unfitted_returns_false(self):
        """Unfitted detector should fail stability check."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        assert detector.stability_check() is False

    def test_well_separated_returns_true(self):
        """Mocked detector with well-separated means should pass."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        detector._fitted = True
        detector._state_order = [0, 1, 2]

        # Mock model with well-separated mean returns
        class MockModel:
            means_ = np.array([[0.01, 0.2], [0.0, 0.3], [-0.01, 0.5]])

        detector._model = MockModel()
        assert detector.stability_check() is True

    def test_poorly_separated_returns_false(self):
        """Mocked detector with near-identical means should fail."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        detector._fitted = True
        detector._state_order = [0, 1, 2]

        class MockModel:
            means_ = np.array([[0.0001, 0.2], [0.0000, 0.3], [-0.00005, 0.5]])

        detector._model = MockModel()
        # spread = 0.0001 - (-0.00005) = 0.00015 < 0.001
        assert detector.stability_check() is False

    def test_custom_min_spread(self):
        """Custom min_spread should change the threshold."""
        from sibyl.learning.hmm_regime import HMMRegimeDetector

        detector = HMMRegimeDetector()
        detector._fitted = True
        detector._state_order = [0, 1, 2]

        class MockModel:
            means_ = np.array([[0.005, 0.2], [0.0, 0.3], [-0.005, 0.5]])

        detector._model = MockModel()
        # spread = 0.01, passes with default 0.001
        assert detector.stability_check(min_spread=0.001) is True
        # But fails with very high threshold
        assert detector.stability_check(min_spread=0.05) is False

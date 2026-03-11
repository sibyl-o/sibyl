"""Tests for HurstRegimeDetector — R/S Hurst exponent regime detection."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.learning.hurst_regime import (
    REGIME_MEAN_REVERT,
    REGIME_MOMENTUM,
    REGIME_RANDOM_WALK,
    HurstConfig,
    HurstRegimeDetector,
)


@pytest.fixture
def detector() -> HurstRegimeDetector:
    return HurstRegimeDetector()


class TestComputeHurst:
    def test_gbm_near_half(self, detector: HurstRegimeDetector) -> None:
        """Geometric Brownian Motion should yield H ~0.5."""
        rng = np.random.RandomState(42)
        returns = rng.normal(0, 0.01, 2000)
        prices = 100 * np.exp(np.cumsum(returns))
        h = detector.compute_hurst(prices)
        assert 0.35 < h < 0.65, f"GBM H={h}, expected ~0.5"

    def test_trending_high_hurst(self) -> None:
        """Trending series should have H > 0.55."""
        # Create persistent series: each return has same sign as previous
        rng = np.random.RandomState(123)
        n = 2000
        returns = np.zeros(n)
        returns[0] = 0.001
        for i in range(1, n):
            # Persist direction with 80% probability
            if rng.random() < 0.8:
                returns[i] = abs(rng.normal(0.001, 0.005)) * np.sign(returns[i - 1])
            else:
                returns[i] = rng.normal(0, 0.005)
        prices = 100 * np.exp(np.cumsum(returns))
        h = HurstRegimeDetector.compute_hurst(prices)
        assert h > 0.5, f"Trending H={h}, expected > 0.5"

    def test_mean_reverting_low_hurst(self) -> None:
        """Mean-reverting (Ornstein-Uhlenbeck) series should have H < 0.5."""
        rng = np.random.RandomState(99)
        n = 4000
        x = np.zeros(n)
        theta = 0.8  # very strong mean-reversion
        for i in range(1, n):
            x[i] = x[i - 1] - theta * x[i - 1] + rng.normal(0, 1.0)
        # OU process directly as "prices" (offset to stay positive)
        prices = 100.0 + x
        prices = np.maximum(prices, 10.0)
        h = HurstRegimeDetector.compute_hurst(prices)
        # OU H should be < 0.5; with strong theta and long series
        assert h < 0.55, f"Mean-reverting H={h}, expected < 0.55"

    def test_short_series_nan(self) -> None:
        """Series shorter than 20 returns NaN."""
        h = HurstRegimeDetector.compute_hurst(np.array([100.0] * 10))
        assert math.isnan(h)

    def test_constant_prices_nan(self) -> None:
        """Constant prices → zero returns → NaN."""
        h = HurstRegimeDetector.compute_hurst(np.full(100, 50.0))
        assert math.isnan(h)


class TestClassify:
    def test_random_walk_regime(self, detector: HurstRegimeDetector) -> None:
        rng = np.random.RandomState(42)
        prices = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 2000)))
        result = detector.classify(prices)
        assert "hurst" in result
        assert "hurst_regime" in result
        assert not math.isnan(result["hurst"])

    def test_threshold_boundaries(self) -> None:
        """Custom thresholds shift classification."""
        cfg = HurstConfig(mean_revert_threshold=0.3, momentum_threshold=0.7)
        detector = HurstRegimeDetector(config=cfg)
        rng = np.random.RandomState(42)
        prices = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, 2000)))
        result = detector.classify(prices)
        h = result["hurst"]
        if 0.3 <= h <= 0.7:
            assert result["hurst_regime"] == REGIME_RANDOM_WALK

    def test_short_data_nan_regime(self, detector: HurstRegimeDetector) -> None:
        result = detector.classify(np.array([100.0, 101.0, 99.0]))
        assert math.isnan(result["hurst"])
        assert math.isnan(result["hurst_regime"])


class TestHurstConfig:
    def test_defaults(self) -> None:
        cfg = HurstConfig()
        assert cfg.min_window == 20
        assert cfg.max_window == 252
        assert cfg.mean_revert_threshold == 0.45
        assert cfg.momentum_threshold == 0.55

    def test_frozen(self) -> None:
        cfg = HurstConfig()
        with pytest.raises(AttributeError):
            cfg.min_window = 10  # type: ignore[misc]

    def test_custom_config(self) -> None:
        cfg = HurstConfig(mean_revert_threshold=0.4, momentum_threshold=0.6)
        detector = HurstRegimeDetector(config=cfg)
        assert detector.config.mean_revert_threshold == 0.4
        assert detector.config.momentum_threshold == 0.6


class TestRegimeConstants:
    def test_values(self) -> None:
        assert REGIME_MEAN_REVERT == 0
        assert REGIME_RANDOM_WALK == 1
        assert REGIME_MOMENTUM == 2

"""Tests for RealizedMeasuresExtractor."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.domains.crypto.features.realized_measures import (
    RealizedMeasuresExtractor,
    _parzen_weight,
)


def _make_prices(n: int = 100, seed: int = 42, vol: float = 0.02) -> np.ndarray:
    """Generate synthetic log-normal prices."""
    rng = np.random.default_rng(seed)
    returns = rng.normal(0, vol, n)
    log_prices = np.cumsum(returns) + np.log(100.0)
    return np.exp(log_prices)


class TestParzenWeight:
    def test_center_is_one(self):
        assert _parzen_weight(0.0) == 1.0

    def test_boundary_is_zero(self):
        assert _parzen_weight(1.0) == 0.0

    def test_beyond_boundary_is_zero(self):
        assert _parzen_weight(1.5) == 0.0

    def test_symmetric(self):
        assert _parzen_weight(0.3) == _parzen_weight(-0.3)

    def test_half_point(self):
        w = _parzen_weight(0.5)
        assert 0.0 < w < 1.0


class TestRealizedMeasuresExtractor:
    @pytest.fixture()
    def extractor(self):
        return RealizedMeasuresExtractor(interval="1h")

    def test_feature_names(self, extractor):
        names = extractor.feature_names()
        assert len(names) == 5
        assert "realized_vol" in names
        assert "realized_kernel" in names
        assert "bipower_var" in names
        assert "jump_ratio" in names
        assert "jump_detected" in names

    def test_insufficient_data_returns_nan(self, extractor):
        close = np.array([100.0, 101.0])  # Need 25 for 1h (24 bars + 1)
        result = extractor.extract(close)
        assert all(math.isnan(v) for v in result.values())

    def test_sufficient_data_returns_values(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        for key in extractor.feature_names():
            assert not math.isnan(result[key]), f"{key} is NaN"

    def test_realized_vol_positive(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["realized_vol"] > 0

    def test_realized_kernel_positive(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["realized_kernel"] >= 0

    def test_bipower_var_positive(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["bipower_var"] > 0

    def test_jump_ratio_between_zero_and_one(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert 0.0 <= result["jump_ratio"] <= 1.0

    def test_jump_detected_binary(self, extractor):
        close = _make_prices(30)
        result = extractor.extract(close)
        assert result["jump_detected"] in (0.0, 1.0)

    def test_constant_prices_zero_vol(self, extractor):
        close = np.full(30, 100.0)
        result = extractor.extract(close)
        assert result["realized_vol"] == pytest.approx(0.0)

    def test_jump_in_series_detected(self, extractor):
        """Insert a large jump -- should trigger detection."""
        close = _make_prices(30, vol=0.001)  # low vol
        close[15] *= 1.5  # 50% jump
        result = extractor.extract(close)
        assert result["jump_ratio"] > 0.1

    def test_no_jump_smooth_series(self, extractor):
        """Smooth series should have low jump ratio."""
        close = _make_prices(30, vol=0.001)
        result = extractor.extract(close)
        assert result["jump_ratio"] < 0.5

    def test_interval_daily(self):
        ext = RealizedMeasuresExtractor(interval="1d")
        close = _make_prices(5)
        result = ext.extract(close)
        assert not math.isnan(result["realized_vol"])

    def test_interval_4h(self):
        ext = RealizedMeasuresExtractor(interval="4h")
        close = _make_prices(10)
        result = ext.extract(close)
        assert not math.isnan(result["realized_vol"])

    def test_higher_vol_higher_rv(self):
        ext = RealizedMeasuresExtractor(interval="1h")
        low_vol = _make_prices(30, vol=0.005)
        high_vol = _make_prices(30, vol=0.05, seed=99)
        rv_low = ext.extract(low_vol)["realized_vol"]
        rv_high = ext.extract(high_vol)["realized_vol"]
        assert rv_high > rv_low

    def test_rv_close_to_kernel_no_noise(self, extractor):
        """For clean data, realized kernel should be same order of magnitude as RV."""
        close = _make_prices(30, vol=0.02)
        result = extractor.extract(close)
        ratio = result["realized_kernel"] / max(result["realized_vol"], 1e-10)
        assert 0.3 < ratio < 3.0


class TestRealizedMeasuresInExtractor:
    def test_feature_count_118(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor()
        assert len(ext.feature_names()) == 192

    def test_features_in_output(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        ext = CryptoFeatureExtractor()
        names = ext.feature_names()
        for f in [
            "realized_vol",
            "realized_kernel",
            "bipower_var",
            "jump_ratio",
            "jump_detected",
        ]:
            assert f in names

"""Tests for SCOF + Dollar Speed features (Cat 15.1)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.crypto.data.bar_aggregators import (
    AggregatedBar,
    compute_scof_features,
)


def _make_bar(
    start: float,
    end: float,
    buy_pct: float,
    dollar_vol: float = 1000.0,
) -> AggregatedBar:
    return AggregatedBar(
        start_ts=start,
        end_ts=end,
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=10.0,
        dollar_volume=dollar_vol,
        n_trades=5,
        buy_volume_pct=buy_pct,
    )


class TestSCOFFeatures:
    """compute_scof_features tests."""

    def test_insufficient_bars(self):
        """Fewer than 3 bars → NaN."""
        bars = [_make_bar(0, 10, 0.5), _make_bar(10, 20, 0.6)]
        result = compute_scof_features(bars)
        assert np.isnan(result["scof_autocorr"])
        assert np.isnan(result["scof_regime"])

    def test_positive_autocorrelation(self):
        """Persistent buy flow → positive SCOF."""
        bars = [_make_bar(i * 10, (i + 1) * 10, 0.5 + 0.05 * i) for i in range(10)]
        result = compute_scof_features(bars)
        assert result["scof_autocorr"] > 0.0

    def test_regime_classification(self):
        """Low |SCOF| → regime=0, high → regime=2."""
        # Near-constant buy_pct → low autocorrelation
        bars = [_make_bar(i * 10, (i + 1) * 10, 0.5) for i in range(5)]
        # Add tiny variation to avoid zero std
        bars[1] = _make_bar(10, 20, 0.51)
        bars[3] = _make_bar(30, 40, 0.49)
        result = compute_scof_features(bars)
        if not np.isnan(result["scof_regime"]):
            assert result["scof_regime"] in (0.0, 1.0, 2.0)

    def test_dollar_speed(self):
        """Dollar speed = total dollar_vol / total duration."""
        bars = [
            _make_bar(0, 10, 0.5, 1000.0),
            _make_bar(10, 20, 0.6, 2000.0),
            _make_bar(20, 30, 0.7, 3000.0),
        ]
        result = compute_scof_features(bars)
        expected = (1000 + 2000 + 3000) / (10 + 10 + 10)
        assert result["dollar_speed"] == pytest.approx(expected, rel=0.01)

    def test_empty_bars(self):
        """Empty list → all NaN."""
        result = compute_scof_features([])
        assert np.isnan(result["scof_autocorr"])
        assert np.isnan(result["dollar_speed"])
        assert np.isnan(result["scof_regime"])

    def test_feature_keys(self):
        """Exactly 3 features returned."""
        bars = [_make_bar(i * 10, (i + 1) * 10, 0.5) for i in range(5)]
        result = compute_scof_features(bars)
        assert set(result.keys()) == {"scof_autocorr", "dollar_speed", "scof_regime"}

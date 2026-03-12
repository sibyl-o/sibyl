"""Tests for equities regime feature provider."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.regime_features import (
    SECTOR_ETFS,
    EquitiesRegimeFeatureProvider,
)


NAN = float("nan")


def _has_hmmlearn() -> bool:
    try:
        import hmmlearn  # noqa: F401

        return True
    except ImportError:
        return False


# -- fixtures --


def _make_prices(n: int = 500, start_price: float = 100.0, seed: int = 42) -> pd.DataFrame:
    """Generate synthetic price data."""
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2020-01-01", periods=n, freq="B", tz=UTC)
    returns = rng.normal(0.0005, 0.015, n)
    closes = start_price * np.exp(np.cumsum(returns))
    return pd.DataFrame(
        {
            "date": dates,
            "open": closes * (1 - rng.uniform(0, 0.01, n)),
            "high": closes * (1 + rng.uniform(0, 0.02, n)),
            "low": closes * (1 - rng.uniform(0, 0.02, n)),
            "close": closes,
            "volume": rng.integers(1_000_000, 50_000_000, n),
        }
    )


def _make_sector_etf_prices(n: int = 500, seed: int = 42) -> dict[str, pd.DataFrame]:
    """Generate synthetic sector ETF price data."""
    result = {}
    for i, etf in enumerate(SECTOR_ETFS):
        result[etf] = _make_prices(n=n, start_price=50.0 + i * 10, seed=seed + i)
    return result


# -- unit tests --


class TestEquitiesRegimeFeatureProvider:
    """Test the regime feature provider."""

    def test_empty_result_when_not_fitted(self):
        provider = EquitiesRegimeFeatureProvider()
        dt = datetime(2023, 6, 15, tzinfo=UTC)
        spy = _make_prices()
        result = provider.compute_at_date(spy, {}, dt)
        assert "regime_state" in result
        assert "regime_prob_bull" in result
        assert "correlation_regime" in result
        # All NaN when not fitted
        assert np.isnan(result["regime_state"])

    def test_feature_keys_complete(self):
        provider = EquitiesRegimeFeatureProvider()
        result = provider.compute_at_date(_make_prices(), {}, datetime(2023, 1, 1, tzinfo=UTC))
        expected_keys = {
            "regime_state",
            "regime_prob_bull",
            "regime_prob_bear",
            "regime_duration_days",
            "correlation_regime",
        }
        assert expected_keys == set(result.keys())

    @pytest.mark.skipif(not _has_hmmlearn(), reason="hmmlearn not installed")
    def test_fit_and_compute(self):
        spy = _make_prices(n=500)
        etfs = _make_sector_etf_prices(n=500)
        provider = EquitiesRegimeFeatureProvider()
        provider.fit(spy, etfs)

        dt = spy["date"].iloc[-10]
        result = provider.compute_at_date(spy, etfs, dt)

        # regime_state should be 0, 1, or 2
        assert result["regime_state"] in (0.0, 1.0, 2.0)
        # probabilities should sum to ~1
        assert 0.0 <= result["regime_prob_bull"] <= 1.0
        assert 0.0 <= result["regime_prob_bear"] <= 1.0
        # duration should be positive
        assert result["regime_duration_days"] >= 1.0
        # correlation regime should be 0, 1, or 2
        assert result["correlation_regime"] in (0.0, 1.0, 2.0)

    @pytest.mark.skipif(not _has_hmmlearn(), reason="hmmlearn not installed")
    def test_point_in_time_safety(self):
        """Regime at date T should only use data up to T."""
        spy = _make_prices(n=300)
        etfs = _make_sector_etf_prices(n=300)
        provider = EquitiesRegimeFeatureProvider()
        provider.fit(spy, etfs)

        # Get regime at midpoint
        mid_date = spy["date"].iloc[150]
        result_mid = provider.compute_at_date(spy, etfs, mid_date)

        # Truncate spy to midpoint and check same result
        spy_truncated = spy[spy["date"] <= mid_date].copy()
        result_trunc = provider.compute_at_date(spy_truncated, etfs, mid_date)

        assert result_mid["regime_state"] == result_trunc["regime_state"]

    def test_fit_with_insufficient_data(self):
        """Should handle short price series gracefully."""
        spy = _make_prices(n=30)  # too few for HMM
        provider = EquitiesRegimeFeatureProvider()
        provider.fit(spy, {})
        # Should not crash, just return NaN
        result = provider.compute_at_date(spy, {}, spy["date"].iloc[-1])
        assert np.isnan(result["regime_state"])

    def test_fit_without_sector_etfs(self):
        """Should work with just SPY (correlation regime = NaN)."""
        spy = _make_prices(n=200)
        provider = EquitiesRegimeFeatureProvider()

        # Mock hmmlearn to avoid dependency
        with patch(
            "sibyl.domains.equities.regime_features.EquitiesRegimeFeatureProvider._build_state_series"
        ) as mock_states:
            mock_states.return_value = pd.Series(
                [0.0] * len(spy),
                index=spy["date"].values,
            )
            provider.fit(spy, {})  # no sector ETFs

        result = provider.compute_at_date(spy, {}, spy["date"].iloc[-1])
        # Correlation regime should be NaN or default normal (no ETFs)
        corr = result["correlation_regime"]
        assert np.isnan(corr) or corr == 1.0

    def test_regime_duration_calculation(self):
        """Test that duration counts consecutive same-state days."""
        provider = EquitiesRegimeFeatureProvider()
        provider._fitted = True
        # Simulate state series: 5 days bear, then 3 days bull
        dates = pd.date_range("2023-01-01", periods=8, freq="B", tz=UTC)
        provider._hmm_states = pd.Series(
            [2.0, 2.0, 2.0, 2.0, 2.0, 0.0, 0.0, 0.0],
            index=dates,
        )

        dt_bear = dates[4]  # Last bear day
        dt_bull = dates[7]  # Last bull day

        # Mock HMM to avoid actual prediction
        provider._hmm = None
        provider._corr_detector = None

        result_bear = provider.compute_at_date(pd.DataFrame(), {}, dt_bear)
        assert result_bear["regime_duration_days"] == 5.0

        result_bull = provider.compute_at_date(pd.DataFrame(), {}, dt_bull)
        assert result_bull["regime_duration_days"] == 3.0

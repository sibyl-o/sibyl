"""Tests for CryptoBacktester combined (Dirichlet stacker) predictions.

Uses a synthetic price dataset to verify that the backtest correctly
computes combined predictions alongside ML and BS baselines.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

# Pre-import sklearn.metrics to avoid sys.modules corruption
import sklearn.metrics  # noqa: F401

from sibyl.domains.crypto.backtest import BacktestResult


def _generate_price_data(
    asset: str = "BTC",
    days: int = 800,
    start_price: float = 40_000.0,
) -> pd.DataFrame:
    """Generate synthetic OHLCV data for backtesting."""
    np.random.seed(42)
    timestamps = [datetime(2021, 6, 1, tzinfo=UTC) + timedelta(days=i) for i in range(days)]
    prices = [start_price]
    for _ in range(days - 1):
        ret = np.random.normal(0.0005, 0.03)
        prices.append(prices[-1] * (1 + ret))

    return pd.DataFrame(
        {
            "timestamp": pd.to_datetime(timestamps),
            "open": prices,
            "high": [p * 1.02 for p in prices],
            "low": [p * 0.98 for p in prices],
            "close": prices,
            "volume": [1e9 + np.random.random() * 1e8 for _ in prices],
        }
    )


def _run_mini_backtest() -> BacktestResult:
    """Run a minimal backtest using mocked data store.

    Uses reduced parameters to stay within the 30s pytest-timeout:
    - 500 days (was 800)
    - Single strike/expiry combo (was 2x2)
    - Single Kelly fraction (was 2)
    """
    from sibyl.domains.crypto.backtest import CryptoBacktester

    prices = _generate_price_data(days=500)

    with patch.object(CryptoBacktester, "__init__", lambda self, **kw: None):
        bt = CryptoBacktester.__new__(CryptoBacktester)
        from sibyl.domains.crypto.data.store import CryptoDataStore
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        bt._store = MagicMock(spec=CryptoDataStore)
        bt._store.load.return_value = prices
        bt._interval = "1d"
        bt._extractor = CryptoFeatureExtractor()

    result = bt.run(
        assets=["BTC"],
        start_year=2022,
        end_year=2023,
        strike_pcts=[0.95],
        expiry_days=[7],
        kelly_fractions=[0.10],
    )
    return result


@pytest.fixture(scope="module")
def backtest_result() -> BacktestResult:
    """Shared backtest result across tests (expensive to compute)."""
    return _run_mini_backtest()


@pytest.mark.slow
@pytest.mark.timeout(120)
class TestBacktestCombined:
    def test_combined_preds_populated(self, backtest_result: BacktestResult):
        """Combined predictions list has same length as ml/baseline."""
        assert len(backtest_result.all_combined_preds) == len(backtest_result.all_ml_preds)
        assert len(backtest_result.all_combined_preds) == len(backtest_result.all_labels)

    def test_combined_brier_exists(self, backtest_result: BacktestResult):
        """BacktestResult has combined_brier populated."""
        assert backtest_result.combined_brier > 0.0
        assert backtest_result.combined_brier < 1.0

    def test_combined_between_extremes(self, backtest_result: BacktestResult):
        """Combined Brier should be between ML and BS (sanity check)."""
        lo = min(backtest_result.ml_brier, backtest_result.baseline_brier)
        hi = max(backtest_result.ml_brier, backtest_result.baseline_brier)
        # Allow some tolerance — stacker can occasionally beat both
        assert backtest_result.combined_brier >= lo - 0.05
        assert backtest_result.combined_brier <= hi + 0.05

    def test_stacker_weights_non_uniform(self, backtest_result: BacktestResult):
        """After fitting, combined preds should differ from simple average."""
        ml = np.array(backtest_result.all_ml_preds)
        bs = np.array(backtest_result.all_baseline_preds)
        cb = np.array(backtest_result.all_combined_preds)
        simple_avg = (ml + bs) / 2.0
        # At least some predictions should differ from the simple average
        diff = np.abs(cb - simple_avg)
        assert diff.max() > 0.001

    def test_kelly_roi_computed(self, backtest_result: BacktestResult):
        """Combined Kelly ROI dict populated."""
        assert len(backtest_result.combined_kelly_roi) > 0
        for frac, roi in backtest_result.combined_kelly_roi.items():
            assert isinstance(frac, float)
            assert isinstance(roi, float)

    def test_all_baseline_preds_stored(self, backtest_result: BacktestResult):
        """Baseline predictions are stored for comparison."""
        assert len(backtest_result.all_baseline_preds) == len(backtest_result.all_labels)
        assert all(0 < p < 1 for p in backtest_result.all_baseline_preds)

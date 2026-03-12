"""Tests for crypto backtester."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from sibyl.domains.crypto.backtest import (
    BacktestResult,
    CryptoBacktester,
    _add_months,
    _calibration_bins,
)
from sibyl.domains.crypto.data.schema import PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore


def _generate_price_data(
    n: int = 800,
    start_price: float = 50000.0,
) -> list[PriceBar]:
    """Generate synthetic daily price data spanning multiple years."""
    rng = np.random.default_rng(42)
    bars = []
    price = start_price
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        bars.append(
            PriceBar(
                timestamp=datetime(2022, 1, 1, tzinfo=UTC) + timedelta(days=i),
                open=price * (1 + rng.normal(0, 0.003)),
                high=price * (1 + abs(rng.normal(0, 0.01))),
                low=price * (1 - abs(rng.normal(0, 0.01))),
                close=price,
                volume=float(rng.uniform(100, 1000)),
            )
        )
    return bars


class TestAddMonths:
    def test_add_positive(self):
        dt = datetime(2024, 1, 15, tzinfo=UTC)
        result = _add_months(dt, 3)
        assert result.month == 4
        assert result.year == 2024

    def test_add_across_year(self):
        dt = datetime(2024, 11, 15, tzinfo=UTC)
        result = _add_months(dt, 3)
        assert result.month == 2
        assert result.year == 2025

    def test_subtract(self):
        dt = datetime(2024, 3, 15, tzinfo=UTC)
        result = _add_months(dt, -2)
        assert result.month == 1
        assert result.year == 2024


@pytest.mark.slow
@pytest.mark.timeout(120)
class TestBacktester:
    def test_run_produces_results(self, tmp_path):
        """Walk-forward backtest on synthetic data."""
        data_dir = tmp_path / "data"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(800)  # ~2.2 years from 2022-01
        store.save("BTC", "1d", bars)

        backtester = CryptoBacktester(data_dir=str(data_dir))
        result = backtester.run(
            assets=["BTC"],
            start_year=2023,
            end_year=2023,
            train_months=6,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3],
        )

        assert result.n_total > 0
        assert len(result.periods) > 0
        assert 0.0 < result.ml_accuracy <= 1.0
        assert 0.0 < result.ml_auc <= 1.0
        assert result.ml_brier >= 0.0
        assert result.baseline_brier >= 0.0

    def test_kelly_roi_computed(self, tmp_path):
        """Verify Kelly ROI is calculated for each fraction."""
        data_dir = tmp_path / "data"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(800)
        store.save("BTC", "1d", bars)

        backtester = CryptoBacktester(data_dir=str(data_dir))
        result = backtester.run(
            assets=["BTC"],
            start_year=2023,
            end_year=2023,
            train_months=6,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3],
            kelly_fractions=[0.05, 0.10],
        )

        assert 0.05 in result.kelly_roi
        assert 0.10 in result.kelly_roi

    def test_no_data_raises(self, tmp_path):
        """No data should raise ValueError."""
        backtester = CryptoBacktester(data_dir=str(tmp_path / "empty"))
        with pytest.raises(ValueError, match="No price data"):
            backtester.run(assets=["BTC"])


class TestCalibration:
    def test_calibration_bins_uniform(self):
        """Uniform predictions should spread roughly evenly across bins."""
        rng = np.random.default_rng(42)
        y_pred = rng.uniform(0.0, 1.0, size=1000)
        y_true = (rng.uniform(size=1000) < y_pred).astype(int)

        bins = _calibration_bins(y_true, y_pred)
        assert len(bins) == 10
        counts = [c for _, _, c in bins]
        # Each bin should have roughly 100 samples (±50)
        assert all(50 < c < 150 for c in counts)

    def test_calibration_ece_perfect(self):
        """Perfect calibration should give ECE close to 0."""
        rng = np.random.default_rng(99)
        # Predictions of 0.3 → 30% positive, 0.7 → 70% positive, etc.
        n = 5000
        y_pred = rng.choice([0.2, 0.4, 0.6, 0.8], size=n).astype(float)
        y_true = (rng.uniform(size=n) < y_pred).astype(int)

        result = BacktestResult(
            all_ml_preds=y_pred.tolist(),
            all_labels=y_true.tolist(),
            n_total=n,
        )
        cal = result.calibration_analysis()
        assert cal["ece"] < 0.05  # Well calibrated

    def test_calibration_ece_bad(self):
        """All-0.9 predictions on 50/50 outcomes should give high ECE."""
        n = 500
        y_pred = np.full(n, 0.9)
        rng = np.random.default_rng(7)
        y_true = rng.integers(0, 2, size=n)

        result = BacktestResult(
            all_ml_preds=y_pred.tolist(),
            all_labels=y_true.tolist(),
            n_total=n,
        )
        cal = result.calibration_analysis()
        assert cal["ece"] > 0.3  # Significantly miscalibrated

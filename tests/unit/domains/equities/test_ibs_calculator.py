"""Tests for IBS (Intraday Body Size) mean reversion calculator."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.ibs_calculator import IBSCalculator, IBSConfig, IBSSignal


# ---------------------------------------------------------------------------
# TestIBSConfig
# ---------------------------------------------------------------------------
class TestIBSConfig:
    def test_defaults(self):
        cfg = IBSConfig()
        assert cfg.lookback_days == 252
        assert cfg.low_threshold == 0.2
        assert cfg.high_threshold == 0.8
        assert cfg.smoothing_window == 5

    def test_custom_values(self):
        cfg = IBSConfig(
            lookback_days=60,
            low_threshold=0.1,
            high_threshold=0.9,
            smoothing_window=10,
        )
        assert cfg.lookback_days == 60
        assert cfg.low_threshold == 0.1
        assert cfg.high_threshold == 0.9
        assert cfg.smoothing_window == 10

    def test_frozen(self):
        cfg = IBSConfig()
        with pytest.raises(AttributeError):
            cfg.lookback_days = 100


# ---------------------------------------------------------------------------
# TestIBSSignal
# ---------------------------------------------------------------------------
class TestIBSSignal:
    def test_creation(self):
        sig = IBSSignal(
            ticker="AAPL",
            date="2025-01-15",
            ibs_raw=0.3,
            ibs_percentile=0.25,
            signal="buy",
        )
        assert sig.ticker == "AAPL"
        assert sig.signal == "buy"

    def test_mutable(self):
        sig = IBSSignal(
            ticker="AAPL",
            date="2025-01-15",
            ibs_raw=0.3,
            ibs_percentile=0.25,
            signal="buy",
        )
        sig.signal = "neutral"
        assert sig.signal == "neutral"


# ---------------------------------------------------------------------------
# TestComputeIBS
# ---------------------------------------------------------------------------
class TestComputeIBS:
    def test_normal_case(self):
        calc = IBSCalculator()
        result = calc.compute_ibs(high=110.0, low=100.0, close=103.0)
        assert result == pytest.approx(0.3)

    def test_flat_bar_high_eq_low(self):
        calc = IBSCalculator()
        result = calc.compute_ibs(high=100.0, low=100.0, close=100.0)
        assert result == 0.5

    def test_close_at_high(self):
        calc = IBSCalculator()
        result = calc.compute_ibs(high=110.0, low=100.0, close=110.0)
        assert result == pytest.approx(1.0)

    def test_close_at_low(self):
        calc = IBSCalculator()
        result = calc.compute_ibs(high=110.0, low=100.0, close=100.0)
        assert result == pytest.approx(0.0)

    def test_midpoint(self):
        calc = IBSCalculator()
        result = calc.compute_ibs(high=120.0, low=100.0, close=110.0)
        assert result == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# TestComputeBatch
# ---------------------------------------------------------------------------
class TestComputeBatch:
    @pytest.fixture()
    def ohlc_df(self):
        """Generate a simple OHLC DataFrame with 30 bars."""
        rng = np.random.default_rng(42)
        n = 30
        close = 100.0 + np.cumsum(rng.normal(0, 1, n))
        high = close + rng.uniform(0.5, 2.0, n)
        low = close - rng.uniform(0.5, 2.0, n)
        opn = close + rng.normal(0, 0.5, n)
        return pd.DataFrame({"open": opn, "high": high, "low": low, "close": close})

    def test_adds_columns(self, ohlc_df):
        calc = IBSCalculator()
        result = calc.compute_batch(ohlc_df)
        assert "ibs_raw" in result.columns
        assert "ibs_smoothed" in result.columns
        assert "ibs_percentile" in result.columns

    def test_ibs_values_bounded(self, ohlc_df):
        calc = IBSCalculator()
        result = calc.compute_batch(ohlc_df)
        assert (result["ibs_raw"] >= 0.0).all()
        assert (result["ibs_raw"] <= 1.0).all()

    def test_percentile_bounded(self, ohlc_df):
        calc = IBSCalculator()
        result = calc.compute_batch(ohlc_df)
        assert (result["ibs_percentile"] >= 0.0).all()
        assert (result["ibs_percentile"] <= 1.0).all()

    def test_flat_bars_produce_half(self):
        df = pd.DataFrame(
            {
                "open": [100.0, 100.0],
                "high": [100.0, 100.0],
                "low": [100.0, 100.0],
                "close": [100.0, 100.0],
            }
        )
        calc = IBSCalculator()
        result = calc.compute_batch(df)
        assert (result["ibs_raw"] == 0.5).all()

    def test_original_unchanged(self, ohlc_df):
        calc = IBSCalculator()
        original_cols = list(ohlc_df.columns)
        calc.compute_batch(ohlc_df)
        assert list(ohlc_df.columns) == original_cols


# ---------------------------------------------------------------------------
# TestGenerateSignal
# ---------------------------------------------------------------------------
class TestGenerateSignal:
    def test_buy_signal(self):
        calc = IBSCalculator()
        # ibs_raw=0.05, all history values are higher → low percentile
        history = [0.3, 0.5, 0.7, 0.6, 0.4, 0.8, 0.9, 0.55, 0.65, 0.45]
        result = calc.generate_signal(0.05, history)
        assert result == "buy"

    def test_sell_signal(self):
        calc = IBSCalculator()
        # ibs_raw=0.95, all history values are lower → high percentile
        history = [0.1, 0.2, 0.3, 0.15, 0.25, 0.05, 0.35, 0.4, 0.12, 0.08]
        result = calc.generate_signal(0.95, history)
        assert result == "sell"

    def test_neutral_signal(self):
        calc = IBSCalculator()
        # ibs_raw=0.5, mixed history → middle percentile
        history = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0]
        result = calc.generate_signal(0.5, history)
        assert result == "neutral"

    def test_empty_history(self):
        calc = IBSCalculator()
        result = calc.generate_signal(0.3, [])
        assert result == "neutral"

    def test_numpy_array_history(self):
        calc = IBSCalculator()
        history = np.array([0.8, 0.9, 0.7, 0.85, 0.95, 0.6, 0.75, 0.88])
        result = calc.generate_signal(0.05, history)
        assert result == "buy"


# ---------------------------------------------------------------------------
# TestBacktestIBS
# ---------------------------------------------------------------------------
class TestBacktestIBS:
    def test_basic_backtest(self):
        """Known data where low IBS days predict positive next-day returns."""
        n = 50
        rng = np.random.default_rng(123)
        close = 100.0 + np.cumsum(rng.normal(0.05, 0.5, n))
        high = close + rng.uniform(1, 3, n)
        low = close - rng.uniform(1, 3, n)
        opn = close + rng.normal(0, 0.3, n)
        df = pd.DataFrame({"open": opn, "high": high, "low": low, "close": close})

        calc = IBSCalculator()
        result = calc.backtest_ibs(df)
        assert "hit_rate" in result
        assert "mean_return" in result
        assert "n_trades" in result
        assert "sharpe" in result
        assert isinstance(result["n_trades"], int)
        assert 0.0 <= result["hit_rate"] <= 1.0

    def test_no_trades(self):
        """All IBS values are high → no buy signals → zero trades."""
        # Close always at high → IBS = 1.0 for every bar
        df = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0, 103.0, 104.0],
                "high": [105.0, 106.0, 107.0, 108.0, 109.0],
                "low": [95.0, 96.0, 97.0, 98.0, 99.0],
                "close": [105.0, 106.0, 107.0, 108.0, 109.0],
            }
        )
        calc = IBSCalculator()
        result = calc.backtest_ibs(df)
        assert result["n_trades"] == 0
        assert result["hit_rate"] == 0.0
        assert result["sharpe"] == 0.0

    def test_custom_config_thresholds(self):
        """More permissive threshold generates more trades."""
        n = 100
        rng = np.random.default_rng(99)
        close = 100.0 + np.cumsum(rng.normal(0, 1, n))
        high = close + rng.uniform(0.5, 2, n)
        low = close - rng.uniform(0.5, 2, n)
        opn = close + rng.normal(0, 0.3, n)
        df = pd.DataFrame({"open": opn, "high": high, "low": low, "close": close})

        strict = IBSCalculator(IBSConfig(low_threshold=0.1))
        permissive = IBSCalculator(IBSConfig(low_threshold=0.5))
        r_strict = strict.backtest_ibs(df)
        r_permissive = permissive.backtest_ibs(df)
        assert r_permissive["n_trades"] >= r_strict["n_trades"]

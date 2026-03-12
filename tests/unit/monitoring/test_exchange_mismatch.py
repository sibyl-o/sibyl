"""Tests for exchange source mismatch flag (Cat 15.3)."""

from __future__ import annotations

import pandas as pd
import pytest

from sibyl.monitoring.data_quality import DataQualityMonitor


class TestExchangeMismatch:
    """DataQualityMonitor.flag_exchange_mismatch tests."""

    def test_no_exchange_column(self):
        """DataFrame without exchange col → False."""
        df = pd.DataFrame({"price": [1, 2, 3]})
        assert DataQualityMonitor.flag_exchange_mismatch(df) is False

    def test_single_exchange(self):
        """All rows same exchange → False."""
        df = pd.DataFrame({"exchange": ["binance", "binance", "binance"]})
        assert DataQualityMonitor.flag_exchange_mismatch(df) is False

    def test_multiple_exchanges(self):
        """Mixed exchanges → True."""
        df = pd.DataFrame({"exchange": ["binance", "coinbase", "binance"]})
        assert DataQualityMonitor.flag_exchange_mismatch(df) is True

    def test_expected_exchange_match(self):
        """All rows match expected → False."""
        df = pd.DataFrame({"exchange": ["binance", "binance"]})
        assert (
            DataQualityMonitor.flag_exchange_mismatch(
                df,
                expected_exchange="binance",
            )
            is False
        )

    def test_expected_exchange_mismatch(self):
        """Some rows don't match expected → True."""
        df = pd.DataFrame({"exchange": ["binance", "coinbase"]})
        assert (
            DataQualityMonitor.flag_exchange_mismatch(
                df,
                expected_exchange="binance",
            )
            is True
        )

    def test_custom_column_name(self):
        """Custom exchange column name works."""
        df = pd.DataFrame({"source": ["A", "B"]})
        assert (
            DataQualityMonitor.flag_exchange_mismatch(
                df,
                exchange_col="source",
            )
            is True
        )

    def test_nan_values_ignored(self):
        """NaN exchange values are dropped before check."""
        df = pd.DataFrame({"exchange": ["binance", None, "binance"]})
        assert DataQualityMonitor.flag_exchange_mismatch(df) is False

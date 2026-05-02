"""Tests for MacroDataProvider."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.shared.macro_provider import MacroDataProvider


@pytest.fixture
def provider(tmp_path) -> MacroDataProvider:
    """Create a MacroDataProvider with test parquet files."""
    # Create test FRED parquets
    dates = pd.date_range("2025-01-01", periods=100, freq="B", tz="UTC")

    # VIXCLS
    vix_df = pd.DataFrame(
        {
            "timestamp": dates,
            "value": np.random.RandomState(42).uniform(12, 35, 100),
        }
    )
    vix_df.to_parquet(tmp_path / "macro_VIXCLS.parquet", index=False)

    # DGS10
    y10_df = pd.DataFrame(
        {
            "timestamp": dates,
            "value": np.random.RandomState(43).uniform(3.5, 5.0, 100),
        }
    )
    y10_df.to_parquet(tmp_path / "macro_DGS10.parquet", index=False)

    # DGS2
    y2_df = pd.DataFrame(
        {
            "timestamp": dates,
            "value": np.random.RandomState(44).uniform(3.0, 4.5, 100),
        }
    )
    y2_df.to_parquet(tmp_path / "macro_DGS2.parquet", index=False)

    return MacroDataProvider(data_dir=str(tmp_path), ttl_seconds=3600)


class TestLoad:
    def test_loads_parquets(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        assert "VIXCLS" in macro
        assert "DGS10" in macro
        assert "DGS2" in macro

    def test_cache_returns_same_dict(self, provider: MacroDataProvider) -> None:
        macro1 = provider.load()
        macro2 = provider.load()
        assert macro1 is macro2  # Same object from cache

    def test_invalidate_forces_reload(self, provider: MacroDataProvider) -> None:
        macro1 = provider.load()
        provider.invalidate()
        macro2 = provider.load()
        assert macro1 is not macro2

    def test_empty_dir_returns_empty(self, tmp_path) -> None:
        p = MacroDataProvider(data_dir=str(tmp_path / "nonexistent"))
        macro = p.load()
        assert len(macro) == 0

    def test_loads_subdir_layout(self, tmp_path) -> None:
        """Equities-style layout: <data_dir>/macro/<SERIES>.parquet."""
        macro_subdir = tmp_path / "macro"
        macro_subdir.mkdir()
        dates = pd.date_range("2025-01-01", periods=50, freq="B", tz="UTC")
        df = pd.DataFrame({"timestamp": dates, "value": np.linspace(15.0, 25.0, 50)})
        df.to_parquet(macro_subdir / "VIXCLS.parquet", index=False)
        p = MacroDataProvider(data_dir=str(tmp_path), ttl_seconds=3600)
        macro = p.load()
        assert "VIXCLS" in macro

    def test_flat_layout_takes_precedence_over_subdir(self, tmp_path) -> None:
        """If both layouts exist for a series, the flat macro_<id>.parquet wins.

        First-match-wins is deterministic; flat is checked first because that
        is the historical convention and we don't want to silently swap in a
        different file when both happen to be present.
        """
        macro_subdir = tmp_path / "macro"
        macro_subdir.mkdir()
        dates = pd.date_range("2025-01-01", periods=10, freq="B", tz="UTC")

        flat = pd.DataFrame({"timestamp": dates, "value": [10.0] * 10})
        flat.to_parquet(tmp_path / "macro_VIXCLS.parquet", index=False)

        sub = pd.DataFrame({"timestamp": dates, "value": [99.0] * 10})
        sub.to_parquet(macro_subdir / "VIXCLS.parquet", index=False)

        p = MacroDataProvider(data_dir=str(tmp_path), ttl_seconds=3600)
        macro = p.load()
        assert macro["VIXCLS"]["value"].iloc[0] == 10.0  # flat wins

    def test_has_timestamp_and_value_columns(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        for df in macro.values():
            assert "timestamp" in df.columns
            assert "value" in df.columns


class TestLatestValue:
    def test_returns_last_value(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        as_of = datetime(2025, 6, 1, tzinfo=UTC)
        val = MacroDataProvider.latest_value(macro, "VIXCLS", as_of)
        assert val is not None
        assert isinstance(val, float)

    def test_none_macro_returns_none(self) -> None:
        val = MacroDataProvider.latest_value(None, "VIXCLS", datetime.now(UTC))
        assert val is None

    def test_missing_series_returns_none(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        val = MacroDataProvider.latest_value(macro, "NONEXISTENT", datetime.now(UTC))
        assert val is None

    def test_before_data_start_returns_none(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        val = MacroDataProvider.latest_value(macro, "VIXCLS", datetime(2020, 1, 1, tzinfo=UTC))
        assert val is None


class TestChangeValue:
    def test_returns_change(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        as_of = datetime(2025, 6, 1, tzinfo=UTC)
        val = MacroDataProvider.change_value(macro, "VIXCLS", as_of, 5)
        assert val is not None
        assert isinstance(val, float)

    def test_insufficient_data_returns_none(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        # Ask for more lookback than available
        val = MacroDataProvider.change_value(
            macro,
            "VIXCLS",
            datetime(2025, 1, 2, tzinfo=UTC),
            500,
        )
        assert val is None


class TestRollingMean:
    def test_returns_mean(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        as_of = datetime(2025, 6, 1, tzinfo=UTC)
        val = MacroDataProvider.rolling_mean(macro, "VIXCLS", as_of, 10)
        assert val is not None
        assert isinstance(val, float)

    def test_insufficient_window_returns_none(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        val = MacroDataProvider.rolling_mean(
            macro,
            "VIXCLS",
            datetime(2025, 1, 2, tzinfo=UTC),
            500,
        )
        assert val is None


class TestSeriesArray:
    def test_returns_array(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        as_of = datetime(2025, 6, 1, tzinfo=UTC)
        arr = MacroDataProvider.series_array(macro, "VIXCLS", as_of, 20)
        assert arr is not None
        assert isinstance(arr, np.ndarray)
        assert len(arr) == 20

    def test_short_data_returns_partial(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        arr = MacroDataProvider.series_array(
            macro,
            "VIXCLS",
            datetime(2025, 1, 10, tzinfo=UTC),
            500,
        )
        assert arr is not None
        assert len(arr) < 500

    def test_none_as_of_returns_none(self, provider: MacroDataProvider) -> None:
        macro = provider.load()
        arr = MacroDataProvider.series_array(macro, "VIXCLS", None, 20)
        assert arr is None

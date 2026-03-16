"""Tests for pandas CoW compatibility helpers."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.compat.cow_guard import (
    CoWInfo,
    cow_info,
    ensure_copy,
    safe_assign,
    safe_clip,
    safe_drop_columns,
    safe_fillna,
    safe_rename_columns,
    safe_replace,
)


@pytest.fixture
def sample_df() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "a": [1.0, 2.0, np.nan, 4.0, 5.0],
            "b": [10, 20, 30, 40, 50],
            "c": ["x", "y", "z", "w", "v"],
        }
    )


class TestCoWInfo:
    def test_returns_info(self):
        info = cow_info()
        assert isinstance(info, CoWInfo)
        assert isinstance(info.pandas_version, str)
        assert isinstance(info.cow_enabled, bool)
        assert isinstance(info.cow_default, bool)
        assert info.migration_safe is True

    def test_version_matches_pandas(self):
        info = cow_info()
        assert info.pandas_version == pd.__version__


class TestSafeAssign:
    def test_conditional_assign(self, sample_df):
        mask = sample_df["b"] > 25
        result = safe_assign(sample_df, "a", mask, 99.0)
        assert result.loc[2, "a"] == 99.0
        assert result.loc[3, "a"] == 99.0
        assert result.loc[0, "a"] == 1.0

    def test_assign_entire_column(self, sample_df):
        result = safe_assign(sample_df, "a", None, 0.0)
        assert all(result["a"] == 0.0)

    def test_returns_same_df(self, sample_df):
        result = safe_assign(sample_df, "a", None, 0.0)
        assert result is sample_df

    def test_with_numpy_mask(self, sample_df):
        mask = np.array([True, False, True, False, True])
        result = safe_assign(sample_df, "b", mask, -1)
        assert result.loc[0, "b"] == -1
        assert result.loc[1, "b"] == 20

    def test_empty_mask(self, sample_df):
        mask = pd.Series([False] * 5)
        result = safe_assign(sample_df, "a", mask, 99.0)
        assert result["a"].tolist()[:2] == [1.0, 2.0]


class TestSafeFillna:
    def test_fills_nan(self, sample_df):
        result = safe_fillna(sample_df, "a", 0.0)
        assert result.loc[2, "a"] == 0.0

    def test_no_nan_no_change(self, sample_df):
        result = safe_fillna(sample_df, "b", -1)
        assert list(result["b"]) == [10, 20, 30, 40, 50]

    def test_returns_same_df(self, sample_df):
        result = safe_fillna(sample_df, "a", 0.0)
        assert result is sample_df


class TestSafeClip:
    def test_clip_both(self, sample_df):
        result = safe_clip(sample_df, "b", lower=15, upper=45)
        assert result.loc[0, "b"] == 15
        assert result.loc[4, "b"] == 45
        assert result.loc[2, "b"] == 30

    def test_clip_lower_only(self, sample_df):
        result = safe_clip(sample_df, "b", lower=25)
        assert result.loc[0, "b"] == 25
        assert result.loc[4, "b"] == 50

    def test_clip_upper_only(self, sample_df):
        result = safe_clip(sample_df, "b", upper=35)
        assert result.loc[0, "b"] == 10
        assert result.loc[4, "b"] == 35


class TestSafeReplace:
    def test_replace_value(self, sample_df):
        result = safe_replace(sample_df, "c", "x", "replaced")
        assert result.loc[0, "c"] == "replaced"
        assert result.loc[1, "c"] == "y"

    def test_replace_numeric(self, sample_df):
        result = safe_replace(sample_df, "b", 10, -10)
        assert result.loc[0, "b"] == -10


class TestSafeRenameColumns:
    def test_rename(self, sample_df):
        result = safe_rename_columns(sample_df, {"a": "alpha", "b": "beta"})
        assert "alpha" in result.columns
        assert "beta" in result.columns
        assert "a" not in result.columns

    def test_rename_nonexistent_ignored(self, sample_df):
        result = safe_rename_columns(sample_df, {"nonexistent": "new"})
        assert list(result.columns) == ["a", "b", "c"]


class TestSafeDropColumns:
    def test_drop_existing(self, sample_df):
        result = safe_drop_columns(sample_df, ["c"])
        assert "c" not in result.columns
        assert "a" in result.columns

    def test_drop_nonexistent_ignored(self, sample_df):
        result = safe_drop_columns(sample_df, ["nonexistent"])
        assert len(result.columns) == 3

    def test_drop_mixed(self, sample_df):
        result = safe_drop_columns(sample_df, ["a", "nonexistent"])
        assert "a" not in result.columns
        assert len(result.columns) == 2


class TestEnsureCopy:
    def test_independent_copy(self, sample_df):
        copy = ensure_copy(sample_df)
        copy["a"] = 999
        assert sample_df.loc[0, "a"] == 1.0

    def test_returns_dataframe(self, sample_df):
        copy = ensure_copy(sample_df)
        assert isinstance(copy, pd.DataFrame)
        assert len(copy) == len(sample_df)

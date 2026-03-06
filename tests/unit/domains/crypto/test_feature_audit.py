"""Tests for feature NaN availability audit in crypto trainer."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.crypto.trainer import CryptoModelTrainer


class TestFeatureAvailabilityReport:
    """Tests for _feature_availability_report() static method."""

    def test_all_populated_features_are_always(self):
        """Features with 100% data should be tier='always'."""
        df = pd.DataFrame({"f1": [1.0, 2.0, 3.0], "f2": [4.0, 5.0, 6.0]})
        report = CryptoModelTrainer._feature_availability_report(df, ["f1", "f2"])
        assert report["f1"]["tier"] == "always"
        assert report["f1"]["available_pct"] == 100.0

    def test_rare_features_below_5_pct(self):
        """Features with <5% data should be tier='rare'."""
        vals = [np.nan] * 99 + [1.0]  # 1% populated
        df = pd.DataFrame({"f1": vals})
        report = CryptoModelTrainer._feature_availability_report(df, ["f1"])
        assert report["f1"]["tier"] == "rare"
        assert report["f1"]["available_pct"] == 1.0

    def test_sometimes_features_5_to_50_pct(self):
        """Features with 5-50% data should be tier='sometimes'."""
        vals = [np.nan] * 80 + [1.0] * 20  # 20% populated
        df = pd.DataFrame({"f1": vals})
        report = CryptoModelTrainer._feature_availability_report(df, ["f1"])
        assert report["f1"]["tier"] == "sometimes"

    def test_usually_features_50_to_95_pct(self):
        """Features with 50-95% data should be tier='usually'."""
        vals = [np.nan] * 20 + [1.0] * 80  # 80% populated
        df = pd.DataFrame({"f1": vals})
        report = CryptoModelTrainer._feature_availability_report(df, ["f1"])
        assert report["f1"]["tier"] == "usually"

    def test_missing_column_is_rare(self):
        """Features not present in DataFrame should be tier='rare' with 0%."""
        df = pd.DataFrame({"f1": [1.0, 2.0]})
        report = CryptoModelTrainer._feature_availability_report(df, ["f1", "f_missing"])
        assert report["f_missing"]["tier"] == "rare"
        assert report["f_missing"]["available_pct"] == 0.0

    def test_empty_dataframe_returns_empty(self):
        """Empty DataFrame returns empty report."""
        df = pd.DataFrame()
        report = CryptoModelTrainer._feature_availability_report(df, ["f1"])
        assert report == {}

    def test_empty_feature_list_returns_empty(self):
        """Empty feature list returns empty report."""
        df = pd.DataFrame({"f1": [1.0]})
        report = CryptoModelTrainer._feature_availability_report(df, [])
        assert report == {}

    def test_report_contains_expected_keys(self):
        """Each entry has available_pct, tier, non_null_count, total."""
        df = pd.DataFrame({"f1": [1.0, np.nan, 3.0]})
        report = CryptoModelTrainer._feature_availability_report(df, ["f1"])
        entry = report["f1"]
        assert "available_pct" in entry
        assert "tier" in entry
        assert "non_null_count" in entry
        assert "total" in entry
        assert entry["non_null_count"] == 2
        assert entry["total"] == 3

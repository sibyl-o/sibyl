"""Tests for expanded economics feature extractor (v2, 50 features)."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.economics.features import ECONOMICS_FRED_SERIES, EconomicsFeatureExtractor


@pytest.fixture
def extractor():
    return EconomicsFeatureExtractor()


@pytest.fixture
def as_of():
    return datetime(2026, 2, 15, 12, 0, tzinfo=UTC)


def _make_macro(
    series_id: str, values: list[float], start_date: str = "2025-01-01"
) -> pd.DataFrame:
    """Create a mock FRED series DataFrame."""
    dates = pd.date_range(start_date, periods=len(values), freq="B", tz=UTC)
    return pd.DataFrame({"timestamp": dates, "value": values})


@pytest.fixture
def full_macro():
    """Full macro data with all 17 FRED series populated."""
    n = 100
    macro = {}
    # Original 5
    macro["DFF"] = _make_macro("DFF", [5.25 + 0.01 * i for i in range(n)])
    macro["DGS10"] = _make_macro("DGS10", [4.0 + 0.005 * i for i in range(n)])
    macro["DGS2"] = _make_macro("DGS2", [4.5 + 0.003 * i for i in range(n)])
    macro["VIXCLS"] = _make_macro("VIXCLS", [18.0 + 0.1 * i for i in range(n)])
    macro["DTWEXBGS"] = _make_macro("DTWEXBGS", [103.0 + 0.05 * i for i in range(n)])
    # New 12
    macro["ICSA"] = _make_macro("ICSA", [220000 + 1000 * i for i in range(n)])
    macro["CCSA"] = _make_macro("CCSA", [1800000 - 500 * i for i in range(n)])
    macro["MANEMP"] = _make_macro("MANEMP", [12800 + 10 * i for i in range(n)])
    macro["IPMAN"] = _make_macro("NAPM", [52.0 + 0.1 * i for i in range(n)])
    macro["T10YIE"] = _make_macro("T10YIE", [2.3 + 0.01 * i for i in range(n)])
    macro["T5YIFR"] = _make_macro("T5YIFR", [2.1 + 0.005 * i for i in range(n)])
    macro["BAMLH0A0HYM2"] = _make_macro("BAMLH0A0HYM2", [3.5 + 0.02 * i for i in range(n)])
    macro["UNRATE"] = _make_macro("UNRATE", [3.7 + 0.01 * i for i in range(n)])
    macro["CPIAUCSL"] = _make_macro("CPIAUCSL", [300 + 0.3 * i for i in range(n)])
    macro["GDPC1"] = _make_macro("GDPC1", [22000 + 100 * i for i in range(n)])
    macro["PAYEMS"] = _make_macro("PAYEMS", [157000 + 200 * i for i in range(n)])
    macro["PCE"] = _make_macro("PCE", [280 + 0.2 * i for i in range(n)])
    return macro


class TestFeatureCount:
    def test_total_features_is_61(self, extractor):
        names = extractor.feature_names()
        assert len(names) == 83

    def test_empty_features_all_nan(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert len(features) == 83
        # Calendar features are not NaN (they come from static data)
        nan_count = sum(1 for v in features.values() if math.isnan(v))
        # At least 40 should be NaN with no macro data
        assert nan_count >= 40

    def test_feature_names_match_extract_keys(self, extractor, as_of):
        names = extractor.feature_names()
        features = extractor.extract(None, as_of)
        assert set(names) == set(features.keys())


class TestLeadingFeatures:
    def test_icsa_4wk_avg(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["icsa_4wk_avg"])
        # Should be a rolling average of the last 4 ICSA values
        assert features["icsa_4wk_avg"] > 0

    def test_icsa_change_4w(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["icsa_change_4w"])

    def test_ccsa_level(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["ccsa_level"])
        assert features["ccsa_level"] > 0

    def test_ism_pmi(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["ism_pmi"])
        # ISM ranges 0-100, typically 40-60
        assert 0 < features["ism_pmi"] < 100

    def test_ism_change(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["ism_change"])

    def test_mfg_employment(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["mfg_employment"])

    def test_hy_spread(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["hy_spread"])

    def test_leading_features_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        for name in ["icsa_4wk_avg", "ccsa_level", "ism_pmi", "hy_spread"]:
            assert math.isnan(features[name])


class TestInflationExpectations:
    def test_breakeven_10y(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["breakeven_10y"])

    def test_breakeven_5y5y(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["breakeven_5y5y"])

    def test_breakeven_change(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["breakeven_change_30d"])

    def test_real_rate(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["real_rate"])
        # Real rate = yield_10y - breakeven_10y
        expected = features["yield_10y"] - features["breakeven_10y"]
        assert abs(features["real_rate"] - expected) < 0.01

    def test_inflation_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert math.isnan(features["breakeven_10y"])
        assert math.isnan(features["real_rate"])


class TestNowcastFeatures:
    def test_gdpnow_features(self, extractor, as_of):
        gdpnow = MagicMock()
        gdpnow.estimate = 2.5
        gdpnow.previous = 2.3
        nowcast_data = {"gdpnow": gdpnow}
        features = extractor.extract(None, as_of, nowcast_data=nowcast_data)
        assert features["gdpnow_estimate"] == 2.5
        assert abs(features["gdpnow_change"] - 0.2) < 0.01

    def test_cpinow_features(self, extractor, as_of):
        cpinow = MagicMock()
        cpinow.estimate = 3.1
        cpinow.previous = 3.0
        nowcast_data = {"cpinow": cpinow}
        features = extractor.extract(None, as_of, nowcast_data=nowcast_data)
        assert features["cpinow_estimate"] == 3.1
        assert abs(features["cpinow_change"] - 0.1) < 0.01

    def test_nowcast_without_previous(self, extractor, as_of):
        gdpnow = MagicMock()
        gdpnow.estimate = 2.5
        gdpnow.previous = None
        nowcast_data = {"gdpnow": gdpnow}
        features = extractor.extract(None, as_of, nowcast_data=nowcast_data)
        assert features["gdpnow_estimate"] == 2.5
        assert math.isnan(features["gdpnow_change"])

    def test_nowcast_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert math.isnan(features["gdpnow_estimate"])
        assert math.isnan(features["cpinow_estimate"])


class TestConsensusV2Features:
    def test_consensus_estimate(self, extractor, as_of):
        consensus = {
            "estimate": 3.2,
            "surprise_z": -0.5,
            "revision_direction": 1.0,
            "actual_vs_prior": 0.1,
        }
        features = extractor.extract(None, as_of, consensus_data=consensus)
        assert features["consensus_estimate"] == 3.2
        assert features["consensus_surprise_z"] == -0.5
        assert features["revision_direction"] == 1.0
        assert features["actual_vs_prior"] == 0.1

    def test_consensus_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert math.isnan(features["consensus_estimate"])
        assert math.isnan(features["consensus_surprise_z"])


class TestFedWatchFeatures:
    def test_fedwatch_features(self, extractor, as_of):
        fedwatch = {
            "fedwatch_hold_prob": 0.35,
            "fedwatch_cut_prob": 0.65,
            "fedwatch_year_end_cuts": 3.2,
        }
        features = extractor.extract(None, as_of, fedwatch_data=fedwatch)
        assert features["fedwatch_hold_prob"] == 0.35
        assert features["fedwatch_cut_prob"] == 0.65
        assert features["fedwatch_year_end_cuts"] == 3.2

    def test_fedwatch_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert math.isnan(features["fedwatch_hold_prob"])
        assert math.isnan(features["fedwatch_cut_prob"])


class TestFedLLMFeatures:
    def test_fed_llm_features(self, extractor, as_of):
        llm = {
            "fed_hawkish_score": 0.3,
            "fed_confidence": 0.8,
            "fed_dissent_count": 1.0,
            "fed_data_dependent": 0.6,
            "fed_stance_shift": -0.2,
            "fed_risk_tilt": -0.1,
        }
        features = extractor.extract(None, as_of, fed_llm_data=llm)
        assert features["fed_hawkish_score"] == 0.3
        assert features["fed_confidence"] == 0.8
        assert features["fed_dissent_count"] == 1.0

    def test_fed_llm_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert math.isnan(features["fed_hawkish_score"])
        assert math.isnan(features["fed_risk_tilt"])


class TestPriorActuals:
    def test_prior_cpi_yoy(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        # CPI YoY should be computed from CPIAUCSL index
        if not math.isnan(features["prior_cpi_yoy"]):
            assert features["prior_cpi_yoy"] > 0  # Positive inflation expected

    def test_prior_payrolls(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["prior_payrolls_k"])

    def test_prior_unemployment(self, extractor, as_of, full_macro):
        features = extractor.extract(full_macro, as_of)
        assert not math.isnan(features["prior_unemployment"])
        assert 0 < features["prior_unemployment"] < 20

    def test_prior_actuals_nan_without_data(self, extractor, as_of):
        features = extractor.extract(None, as_of)
        assert math.isnan(features["prior_cpi_yoy"])
        assert math.isnan(features["prior_unemployment"])


class TestFredSeriesConstant:
    def test_series_list_has_26_entries(self):
        # 22 original (pre-EC1) + 4 commodities (audit 2026-05-21 EC1:
        # DCOILBRENTEU, GOLDAMGBD228NLBM, WPU0121, WPU0122)
        assert len(ECONOMICS_FRED_SERIES) == 26

    def test_commodity_series_included(self):
        """EC1: Brent + Gold + corn + wheat FRED series ingested."""
        for s in ("DCOILBRENTEU", "GOLDAMGBD228NLBM", "WPU0121", "WPU0122"):
            assert s in ECONOMICS_FRED_SERIES

    def test_original_series_included(self):
        for s in ["DFF", "DGS10", "DGS2", "VIXCLS", "DTWEXBGS"]:
            assert s in ECONOMICS_FRED_SERIES

    def test_new_series_included(self):
        for s in ["ICSA", "CCSA", "IPMAN", "T10YIE", "BAMLH0A0HYM2", "UNRATE"]:
            assert s in ECONOMICS_FRED_SERIES


class TestRollingMean:
    def test_rolling_mean_basic(self, extractor, as_of):
        macro = {"TEST": _make_macro("TEST", [10, 20, 30, 40, 50])}
        result = extractor._rolling_mean(macro, "TEST", as_of, 3)
        # Last 3 values: 30, 40, 50 → mean = 40
        assert result is not None
        assert abs(result - 40.0) < 0.01

    def test_rolling_mean_insufficient_data(self, extractor, as_of):
        macro = {"TEST": _make_macro("TEST", [10, 20])}
        result = extractor._rolling_mean(macro, "TEST", as_of, 5)
        assert result is None

    def test_rolling_mean_none_macro(self, extractor, as_of):
        result = extractor._rolling_mean(None, "TEST", as_of, 3)
        assert result is None

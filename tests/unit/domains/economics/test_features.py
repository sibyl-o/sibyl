"""Tests for economics feature extractor."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.domains.economics.features import EconomicsFeatureExtractor


@pytest.fixture
def extractor():
    return EconomicsFeatureExtractor()


def _make_macro(n: int = 60) -> dict[str, pd.DataFrame]:
    """Create synthetic macro data for feature extraction."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)
    return {
        "DFF": pd.DataFrame({"timestamp": ts, "value": [5.33] * n}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [4.5 + i * 0.01 for i in range(n)]}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [4.2 + i * 0.005 for i in range(n)]}),
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [13.5 + i * 0.1 for i in range(n)]}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [104.0 + i * 0.1 for i in range(n)]}),
    }


class TestFeatureCount:
    def test_feature_count(self, extractor):
        assert len(extractor.feature_names()) == 71


class TestRatesFeatures:
    def test_rates_with_data(self, extractor):
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert not math.isnan(features["fed_funds_rate"])
        assert features["fed_funds_rate"] == pytest.approx(5.33)
        assert not math.isnan(features["yield_10y"])
        assert not math.isnan(features["yield_2y"])
        assert not math.isnan(features["yield_curve"])

    def test_yield_curve_positive(self, extractor):
        """10y > 2y → positive yield curve."""
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        # 10y starts at 4.5, 2y starts at 4.2 → positive
        assert features["yield_curve"] > 0

    def test_rate_momentum(self, extractor):
        """Flat fed funds → rate_momentum near zero."""
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        # Fed funds is constant 5.33 → momentum should be ~0
        assert features["rate_momentum"] == pytest.approx(0.0, abs=0.01)

    def test_no_macro_data(self, extractor):
        """Without macro data, all rates features should be NaN."""
        features = extractor.extract(None, datetime(2024, 2, 15, tzinfo=UTC))
        assert math.isnan(features["fed_funds_rate"])
        assert math.isnan(features["yield_curve"])


class TestVolatilityFeatures:
    def test_vix_level_low(self, extractor):
        """VIX < 15 → vix_level=0."""
        macro = _make_macro()
        # Early dates: VIX = 13.5 + 0.1*i, for i=0 → 13.5 < 15
        as_of = datetime(2024, 1, 5, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert features["vix"] < 15
        assert features["vix_level"] == 0.0

    def test_vix_level_normal(self, extractor):
        """VIX 15-25 → vix_level=1."""
        macro = _make_macro()
        # Day 20: VIX = 13.5 + 2.0 = 15.5
        as_of = datetime(2024, 1, 21, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert 15 <= features["vix"] < 25
        assert features["vix_level"] == 1.0

    def test_vix_change(self, extractor):
        """VIX changes by 0.1/day → 5-day change ≈ 0.5."""
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert not math.isnan(features["vix_change_7d"])
        assert features["vix_change_7d"] == pytest.approx(0.5, abs=0.01)


class TestCalendarFeatures:
    def test_fomc_day(self, extractor):
        """On an FOMC day, days_to_fomc should be 0."""
        macro = _make_macro()
        as_of = datetime(2024, 1, 31, 14, 0, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert features["days_to_fomc"] == 0
        assert features["is_fomc_week"] == 1.0

    def test_non_fomc_week(self, extractor):
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert features["is_fomc_week"] == 0.0

    def test_calendar_no_macro_still_works(self, extractor):
        """Calendar features don't need macro data."""
        features = extractor.extract(None, datetime(2024, 1, 31, 14, 0, tzinfo=UTC))
        assert features["days_to_fomc"] == 0  # FOMC day


class TestTrendFeatures:
    def test_dxy_available(self, extractor):
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert not math.isnan(features["dxy"])

    def test_dxy_change(self, extractor):
        """DXY increases by 0.1/day → 20-day change ≈ 2.0."""
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert not math.isnan(features["dxy_change_30d"])
        assert features["dxy_change_30d"] == pytest.approx(2.0, abs=0.01)

    def test_rate_trend_flat(self, extractor):
        """Constant fed funds rate → trend near 0 or NaN."""
        macro = _make_macro()
        as_of = datetime(2024, 2, 28, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        if not math.isnan(features["rate_trend_90d"]):
            # Flat rate → correlation with time ≈ 0
            assert features["rate_trend_90d"] == pytest.approx(0.0, abs=0.1)


class TestConsensusFeatures:
    def test_prior_value(self, extractor):
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of, prior_value=3.1)

        assert features["prior_value"] == pytest.approx(3.1)

    def test_surprise_direction(self, extractor):
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of, prior_surprise=1.0)

        assert features["surprise_direction"] == pytest.approx(1.0)

    def test_no_consensus_data(self, extractor):
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert math.isnan(features["prior_value"])
        assert math.isnan(features["surprise_direction"])


class TestAllFeaturesReturned:
    def test_all_features_present(self, extractor):
        """Extract should return all named features."""
        macro = _make_macro()
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        expected = set(extractor.feature_names())
        assert set(features.keys()) == expected


# ── Inflation regime features (Item 2.6) ─────────────────────────────

import numpy as np


def _make_macro_with_cpi_hy(
    n: int = 60,
    cpi_direction: str = "up",
) -> dict[str, pd.DataFrame]:
    """Create macro data with CPI and HY OAS for inflation regime tests."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)

    # CPI index levels — monthly-ish data
    base_cpi = 310.0
    if cpi_direction == "up":
        cpi_vals = [base_cpi + i * 0.3 for i in range(n)]  # rising
    elif cpi_direction == "down":
        cpi_vals = [base_cpi - i * 0.3 for i in range(n)]  # falling
    else:
        # Mixed: alternating up/down
        cpi_vals = [base_cpi + (0.3 if i % 2 == 0 else -0.3) for i in range(n)]

    hy_vals = [350.0 + i * 0.5 for i in range(n)]

    macro = _make_macro(n)
    macro["CPIAUCSL"] = pd.DataFrame({"timestamp": ts, "value": cpi_vals})
    macro["BAMLH0A0HYM2"] = pd.DataFrame({"timestamp": ts, "value": hy_vals})
    return macro


class TestInflationRegimeFeatures:
    def test_cpi_rising_inflation_up(self, extractor):
        """Two consecutive positive MoM → inflation_regime = 2 (UP)."""
        macro = _make_macro_with_cpi_hy(60, "up")
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)
        assert features["inflation_regime"] == 2.0

    def test_cpi_falling_inflation_down(self, extractor):
        """Two consecutive negative MoM → inflation_regime = 0 (DOWN)."""
        macro = _make_macro_with_cpi_hy(60, "down")
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)
        assert features["inflation_regime"] == 0.0

    def test_cpi_mixed_stable(self, extractor):
        """Mixed MoM → inflation_regime = 1 (STABLE)."""
        macro = _make_macro_with_cpi_hy(60, "mixed")
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)
        assert features["inflation_regime"] == 1.0

    def test_hy_oas_zscore_computed(self, extractor):
        macro = _make_macro_with_cpi_hy(60)
        as_of = datetime(2024, 2, 15, tzinfo=UTC)
        features = extractor.extract(macro, as_of)
        assert not math.isnan(features["hy_oas_spread_zscore_1yr"])

    def test_none_macro_all_nan(self, extractor):
        features = extractor.extract(None, datetime(2024, 2, 15, tzinfo=UTC))
        assert math.isnan(features["inflation_regime"])
        assert math.isnan(features["cpi_mom_2m_direction"])
        assert math.isnan(features["stock_bond_corr_60d"])
        assert math.isnan(features["hy_oas_spread_zscore_1yr"])

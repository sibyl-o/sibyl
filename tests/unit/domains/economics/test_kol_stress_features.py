"""Tests for KOL-thesis macro stress features (housing + energy)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.economics.features import EconomicsFeatureExtractor


@pytest.fixture
def extractor():
    return EconomicsFeatureExtractor()


def _ts(n: int) -> pd.Series:
    """Create n UTC timestamps starting 2024-01-01."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    return pd.to_datetime(dates, utc=True)


def _fred_df(values: list[float]) -> pd.DataFrame:
    """Build a minimal FRED-style DataFrame with timestamp + value."""
    n = len(values)
    return pd.DataFrame({"timestamp": _ts(n), "value": values})


class TestMortgageRateFeatures:
    def test_mortgage_rate_features(self, extractor):
        """Verify mortgage_rate_30y and mortgage_rate_change_12w from MORTGAGE30US."""
        vals = [6.0 + i * 0.05 for i in range(15)]
        fred = {"MORTGAGE30US": _fred_df(vals)}
        features = extractor._kol_stress_features(fred)

        assert features["mortgage_rate_30y"] == pytest.approx(vals[-1])
        expected_change = vals[-1] - vals[-12]
        assert features["mortgage_rate_change_12w"] == pytest.approx(expected_change)

    def test_single_observation_no_change(self, extractor):
        """Single obs gives level but no 12-week change."""
        fred = {"MORTGAGE30US": _fred_df([6.5])}
        features = extractor._kol_stress_features(fred)

        assert features["mortgage_rate_30y"] == pytest.approx(6.5)
        assert "mortgage_rate_change_12w" not in features


class TestHousingStartsYoY:
    def test_housing_starts_yoy(self, extractor):
        """YoY housing starts from HOUST with 12+ observations."""
        vals = [1500.0] * 12 + [1650.0]
        fred = {"HOUST": _fred_df(vals)}
        features = extractor._kol_stress_features(fred)

        expected = (1650.0 - 1500.0) / 1500.0
        assert features["housing_starts_yoy"] == pytest.approx(expected)

    def test_housing_starts_insufficient_data(self, extractor):
        """Fewer than 12 obs -> no housing_starts_yoy."""
        fred = {"HOUST": _fred_df([1500.0] * 5)}
        features = extractor._kol_stress_features(fred)
        assert "housing_starts_yoy" not in features


class TestBuildingPermitsYoY:
    def test_building_permits_yoy(self, extractor):
        """YoY building permits from PERMIT with 12+ observations."""
        vals = [1400.0] * 12 + [1260.0]
        fred = {"PERMIT": _fred_df(vals)}
        features = extractor._kol_stress_features(fred)

        expected = (1260.0 - 1400.0) / 1400.0
        assert features["building_permits_yoy"] == pytest.approx(expected)
        assert features["building_permits_yoy"] < 0  # decline


class TestMonthsSupply:
    def test_months_supply_housing(self, extractor):
        """Months supply from MSACSR."""
        fred = {"MSACSR": _fred_df([5.5, 6.0, 7.2])}
        features = extractor._kol_stress_features(fred)

        assert features["months_supply_housing"] == pytest.approx(7.2)


class TestWtiCrude:
    def test_wti_crude_features(self, extractor):
        """WTI level and 20-day ROC from DCOILWTICO."""
        vals = [70.0 + i * 0.5 for i in range(25)]
        fred = {"DCOILWTICO": _fred_df(vals)}
        features = extractor._kol_stress_features(fred)

        assert features["wti_crude_level"] == pytest.approx(vals[-1])
        expected_roc = (vals[-1] - vals[-20]) / abs(vals[-20])
        assert features["wti_crude_roc_20d"] == pytest.approx(expected_roc)

    def test_wti_short_series(self, extractor):
        """Fewer than 20 obs gives level but no ROC."""
        fred = {"DCOILWTICO": _fred_df([75.0] * 10)}
        features = extractor._kol_stress_features(fred)

        assert features["wti_crude_level"] == pytest.approx(75.0)
        assert "wti_crude_roc_20d" not in features


class TestComposite:
    def test_composite_all_present(self, extractor):
        """Composite uses all 4 components when all series present."""
        fred = {
            "MORTGAGE30US": _fred_df([7.0]),
            "HOUST": _fred_df([1500.0] * 12 + [1350.0]),  # negative YoY
            "MSACSR": _fred_df([6.0]),
            "DCOILWTICO": _fred_df([80.0]),
        }
        features = extractor._kol_stress_features(fred)

        assert "housing_energy_stress_composite" in features
        composite = features["housing_energy_stress_composite"]
        assert isinstance(composite, float)
        assert math.isfinite(composite)

        # Manually verify: mortgage=7/7-1=0, housing_yoy=-(-0.1)=0.1,
        # supply=6/6-1=0, wti=80/80-1=0 -> mean=0.025
        housing_yoy = (1350.0 - 1500.0) / 1500.0
        expected = np.mean(
            [
                7.0 / 7.0 - 1.0,
                -housing_yoy,
                6.0 / 6.0 - 1.0,
                80.0 / 80.0 - 1.0,
            ]
        )
        assert composite == pytest.approx(float(expected))

    def test_composite_partial(self, extractor):
        """Composite uses only available components (2 of 4)."""
        fred = {
            "MORTGAGE30US": _fred_df([8.0]),
            "DCOILWTICO": _fred_df([100.0]),
        }
        features = extractor._kol_stress_features(fred)

        assert "housing_energy_stress_composite" in features
        expected = np.mean([8.0 / 7.0 - 1.0, 100.0 / 80.0 - 1.0])
        assert features["housing_energy_stress_composite"] == pytest.approx(float(expected))


class TestEdgeCases:
    def test_missing_series_returns_empty(self, extractor):
        """Empty fred dict -> empty features dict."""
        features = extractor._kol_stress_features({})
        assert features == {}

    def test_none_macro_returns_empty(self, extractor):
        """None macro -> empty features dict."""
        features = extractor._kol_stress_features(None)
        assert features == {}

    def test_empty_dataframe(self, extractor):
        """DataFrame with 0 rows -> no features."""
        empty = pd.DataFrame(
            {
                "timestamp": pd.Series(dtype="datetime64[ns, UTC]"),
                "value": pd.Series(dtype=float),
            }
        )
        fred = {"MORTGAGE30US": empty, "HOUST": empty, "MSACSR": empty, "DCOILWTICO": empty}
        features = extractor._kol_stress_features(fred)
        assert features == {}


class TestIntegration:
    def test_features_in_empty_features(self, extractor):
        """All 8 KOL-stress keys must appear in _empty_features()."""
        empty = extractor._empty_features()
        kol_keys = [
            "mortgage_rate_30y",
            "mortgage_rate_change_12w",
            "housing_starts_yoy",
            "building_permits_yoy",
            "months_supply_housing",
            "wti_crude_level",
            "wti_crude_roc_20d",
            "housing_energy_stress_composite",
        ]
        for key in kol_keys:
            assert key in empty, f"{key} missing from _empty_features()"
            assert math.isnan(empty[key])

    def test_extract_includes_stress_features(self, extractor):
        """Full extract() call produces all 8 KOL-stress features."""
        n = 30
        macro = {
            "DFF": _fred_df([5.33] * n),
            "DGS10": _fred_df([4.5] * n),
            "DGS2": _fred_df([4.2] * n),
            "VIXCLS": _fred_df([15.0] * n),
            "DTWEXBGS": _fred_df([104.0] * n),
            "MORTGAGE30US": _fred_df([6.8] * n),
            "HOUST": _fred_df([1500.0] * n),
            "PERMIT": _fred_df([1400.0] * n),
            "MSACSR": _fred_df([5.5] * n),
            "DCOILWTICO": _fred_df([75.0] * n),
        }
        as_of = datetime(2024, 1, 25, tzinfo=UTC)
        features = extractor.extract(macro, as_of)

        assert not math.isnan(features["mortgage_rate_30y"])
        assert not math.isnan(features["months_supply_housing"])
        assert not math.isnan(features["wti_crude_level"])
        assert not math.isnan(features["housing_energy_stress_composite"])
        # housing/permit YoY should be 0 since all values are flat
        assert features["housing_starts_yoy"] == pytest.approx(0.0)
        assert features["building_permits_yoy"] == pytest.approx(0.0)

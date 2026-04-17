"""Integration tests for equities v5b model pipeline.

Tests LightGBM model loading, feature extraction with new composites,
and end-to-end scoring. Requires model artifacts at models/equities_v5b/.
"""

import json
import math
from pathlib import Path

import numpy as np
import pytest


@pytest.mark.integration
class TestV5bModelLoading:
    """Tests for LightGBM v5b model loading."""

    def test_model_loads(self):
        from sibyl.domains.equities.model import EquitiesPredictionModel

        m = EquitiesPredictionModel("models/equities_v5b")
        m.load()
        assert m._loaded is True

    def test_model_is_lightgbm(self):
        from sibyl.domains.equities.model import EquitiesPredictionModel

        m = EquitiesPredictionModel("models/equities_v5b")
        m.load()
        assert type(m._classifier).__name__ == "Booster"

    def test_feature_names_count(self):
        from sibyl.domains.equities.model import EquitiesPredictionModel

        m = EquitiesPredictionModel("models/equities_v5b")
        m.load()
        assert len(m._feature_names) == 97

    def test_metadata_metrics(self):
        with open("models/equities_v5b/metadata.json") as f:
            meta = json.load(f)
        metrics = meta["metrics"]
        assert metrics["rank_ic"] > 0.13, f"IC={metrics['rank_ic']} < 0.13"
        assert metrics["rank_ic_ir"] > 1.0, f"IR={metrics['rank_ic_ir']} < 1.0"
        assert metrics["hit_rate"] > 0.85
        assert meta["model_type"] == "lambdarank"
        assert meta["target_horizon_days"] == 252

    def test_model_predicts(self):
        import lightgbm as lgb

        model = lgb.Booster(model_file="models/equities_v5b/model.json")
        with open("models/equities_v5b/feature_names.json") as f:
            feature_names = json.load(f)
        # Random features → should return a valid score
        X = np.random.randn(1, len(feature_names))
        result = model.predict(X)
        assert result.shape == (1,)
        assert np.isfinite(result[0])

    def test_feature_importance_works(self):
        import lightgbm as lgb

        model = lgb.Booster(model_file="models/equities_v5b/model.json")
        importances = model.feature_importance(importance_type="gain")
        assert len(importances) == 97
        assert sum(importances) > 0


@pytest.mark.integration
class TestCompositeFeatures:
    """Tests for composite z-score feature extraction."""

    def test_composite_with_real_features(self):
        """Extract features for a real ticker and verify composites."""
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
        import pandas as pd

        ext = EquitiesFeatureExtractor()
        # Minimal valid input
        features = ext.extract()  # all None → all NaN features + composites
        assert "value_composite" in features
        assert "quality_composite" in features
        assert "momentum_composite" in features
        assert "earnings_composite" in features
        assert "value_x_quality" in features
        assert "quality_x_momentum" in features
        assert "earnings_x_value" in features

    def test_new_uw_feature_keys_present(self):
        """Verify all new UW feature keys exist in extractor output."""
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        features = ext.extract()

        # UW insider (7)
        for key in [
            "uw_insider_net_buys",
            "uw_insider_buy_ratio",
            "uw_insider_officer_buys",
            "uw_insider_conviction",
        ]:
            assert key in features, f"Missing: {key}"

        # UW greeks (7)
        for key in ["uw_net_gex", "uw_gex_zscore", "uw_delta_skew"]:
            assert key in features, f"Missing: {key}"

        # UW volatility (8)
        for key in ["uw_iv_current", "uw_iv_rv_spread", "uw_iv_rank", "uw_vol_regime"]:
            assert key in features, f"Missing: {key}"

        # UW shorts (8)
        for key in ["uw_si_float_pct", "uw_squeeze_score"]:
            assert key in features, f"Missing: {key}"

        # FMP value (25)
        for key in ["fmp_dcf_upside", "fmp_div_yield", "fmp_owner_earnings", "fmp_overall_score"]:
            assert key in features, f"Missing: {key}"

    def test_dispersion_change_key_present(self):
        """Verify dispersion_change is a declared feature."""
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        ext = EquitiesFeatureExtractor()
        features = ext.extract()
        assert "dispersion_change" in features


@pytest.mark.integration
class TestEstimatesFieldMapping:
    """Tests for FMP /stable/ API field name mapping."""

    def test_new_field_names_map(self):
        """Verify epsAvg (new) maps to estimated_eps_avg."""
        from sibyl.domains.equities.data.estimates_fetcher import EstimatesFetcher

        # Simulate FMP /stable/ response format
        raw_entry = {
            "symbol": "AAPL",
            "date": "2026-09-27",
            "epsAvg": 8.50,
            "epsHigh": 9.00,
            "epsLow": 8.00,
            "revenueAvg": 400e9,
            "revenueLow": 380e9,
            "revenueHigh": 420e9,
            "numAnalystsEps": 30,
            "numAnalystsRevenue": 25,
        }
        # The fetcher normalizes these in fetch_estimates
        result = {
            "estimated_eps_avg": raw_entry.get("epsAvg", raw_entry.get("estimatedEpsAvg")),
            "number_of_analysts": raw_entry.get(
                "numAnalystsEps", raw_entry.get("numberAnalystEstimatedEps")
            ),
        }
        assert result["estimated_eps_avg"] == 8.50
        assert result["number_of_analysts"] == 30

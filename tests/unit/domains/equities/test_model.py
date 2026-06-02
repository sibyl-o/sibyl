"""Tests for EquitiesPredictionModel."""

from __future__ import annotations

from datetime import UTC
from unittest.mock import MagicMock

import numpy as np

from sibyl.domains.base import ContractMetadata
from sibyl.domains.equities.model import EquitiesPredictionModel

# ------------------------------------------------------------------ #
#  Model initialization                                               #
# ------------------------------------------------------------------ #


class TestModelInit:
    def test_default_not_loaded(self) -> None:
        model = EquitiesPredictionModel()
        assert not model.is_loaded

    def test_predict_returns_half_when_unloaded(self) -> None:
        model = EquitiesPredictionModel()
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        assert model.predict("AAPL", meta) == 0.5

    def test_predict_full_returns_zero_confidence_when_unloaded(self) -> None:
        model = EquitiesPredictionModel()
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        result = model.predict_full("AAPL", meta)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0


# ------------------------------------------------------------------ #
#  _extract_features passes all params                                #
# ------------------------------------------------------------------ #


class TestExtractFeatures:
    def test_passes_all_params_to_extractor(self) -> None:
        """Verify _extract_features passes all context keys to the extractor."""
        model = EquitiesPredictionModel()

        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {"feat_a": 1.0, "feat_b": 2.0}
        model._feature_extractor = mock_extractor

        context = {
            "prices": "prices_data",
            "fundamentals": "fund_data",
            "llm_analysis": "llm_data",
            "insider_signals": "insider_data",
            "macro": "macro_data",
            "as_of": "as_of_data",
            "news_signals": "news_data",
            "institutional_signals": "inst_data",
            "short_interest_signals": "short_data",
            "estimates_data": "est_data",
            "options_flow": "opt_data",
            "congressional_signals": "cong_data",
            "price_target_data": "pt_data",
            "cross_domain_signals": "xd_data",
            "financial_scores": "fs_data",
            "fmp_technical": "tech_data",
        }

        result = model._extract_features("AAPL", context)

        # C12: verify ALL extractor params are wired through
        call_kwargs = mock_extractor.extract.call_args.kwargs
        assert call_kwargs["prices"] == "prices_data"
        assert call_kwargs["fundamentals"] == "fund_data"
        assert call_kwargs["llm_analysis"] == "llm_data"
        assert call_kwargs["as_of"] == "as_of_data"
        # New params from C12 fix — passed as None when not in context
        assert "sector_etf_prices" in call_kwargs
        assert "spy_prices" in call_kwargs
        assert "grades_signals" in call_kwargs
        assert "growth_signals" in call_kwargs
        assert "regime_features" in call_kwargs
        assert "options_iv_features" in call_kwargs
        assert "filings_data" in call_kwargs
        assert "kol_signals" in call_kwargs
        assert "fundamentals_history" in call_kwargs
        assert "ownership_composite" in call_kwargs
        assert result == {"feat_a": 1.0, "feat_b": 2.0}

    def test_missing_context_keys_pass_none(self) -> None:
        """Missing context keys should pass None (not KeyError)."""
        model = EquitiesPredictionModel()

        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {}
        model._feature_extractor = mock_extractor

        # Only pass prices — everything else missing
        model._extract_features("AAPL", {"prices": "some_data"})

        call_kwargs = mock_extractor.extract.call_args.kwargs
        assert call_kwargs["prices"] == "some_data"
        assert call_kwargs["fundamentals"] is None
        assert call_kwargs["as_of"] is None
        assert call_kwargs["news_signals"] is None
        assert call_kwargs["institutional_signals"] is None
        assert call_kwargs["short_interest_signals"] is None
        assert call_kwargs["estimates_data"] is None
        assert call_kwargs["options_flow"] is None
        assert call_kwargs["congressional_signals"] is None

    def test_as_of_forwarded_to_extractor(self) -> None:
        """as_of from context should be forwarded to extractor.extract()."""
        from datetime import datetime

        model = EquitiesPredictionModel()
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {}
        model._feature_extractor = mock_extractor

        now = datetime(2026, 1, 15, tzinfo=UTC)
        model._extract_features("AAPL", {"as_of": now})

        call_kwargs = mock_extractor.extract.call_args.kwargs
        assert call_kwargs["as_of"] is now

    def test_lazy_creates_extractor(self) -> None:
        """Feature extractor should be lazily created on first call."""
        model = EquitiesPredictionModel()
        assert model._feature_extractor is None

        model._extract_features("AAPL", {})
        assert model._feature_extractor is not None

        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        assert isinstance(model._feature_extractor, EquitiesFeatureExtractor)


# ------------------------------------------------------------------ #
#  Load / unload                                                      #
# ------------------------------------------------------------------ #


class TestLoadUnload:
    def test_load_no_model_dir(self) -> None:
        model = EquitiesPredictionModel(model_dir="")
        model.load()
        assert not model.is_loaded

    def test_load_nonexistent_dir(self, tmp_path) -> None:
        model = EquitiesPredictionModel(model_dir=str(tmp_path / "nope"))
        model.load()
        assert not model.is_loaded

    def test_unload_resets_state(self) -> None:
        model = EquitiesPredictionModel()
        model._loaded = True
        model._feature_extractor = MagicMock()
        model.unload()
        assert not model.is_loaded
        assert model._feature_extractor is None
        assert model._classifier is None

    def test_model_metadata_empty_default(self) -> None:
        model = EquitiesPredictionModel()
        assert model.model_metadata == {}

    def test_unload_clears_bayesian_expert(self) -> None:
        model = EquitiesPredictionModel()
        model._bayesian_expert = MagicMock()
        model._loaded = True
        model.unload()
        assert model._bayesian_expert is None


# ------------------------------------------------------------------ #
#  Bayesian blending                                                   #
# ------------------------------------------------------------------ #


class TestBayesianBlending:
    def _make_loaded_model(self) -> EquitiesPredictionModel:
        """Create a model with mocked XGBoost and features."""
        model = EquitiesPredictionModel()
        model._loaded = True
        # M3: Need >= _MIN_FEATURES_FOR_INFERENCE (5) features to pass threshold
        model._feature_names = ["feat_a", "feat_b", "feat_c", "feat_d", "feat_e"]

        mock_classifier = MagicMock()
        mock_classifier.predict_proba.return_value = np.array([[0.3, 0.7]])
        mock_classifier.feature_importances_ = np.array([0.3, 0.2, 0.2, 0.2, 0.1])
        model._classifier = mock_classifier

        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {
            "feat_a": 1.0,
            "feat_b": 2.0,
            "feat_c": 3.0,
            "feat_d": 4.0,
            "feat_e": 5.0,
        }
        model._feature_extractor = mock_extractor

        return model

    def test_predict_full_with_bayesian_expert(self) -> None:
        """When Bayesian expert is loaded, probability is 50/50 blend."""
        model = self._make_loaded_model()

        # Mock Bayesian expert returning 0.4
        mock_bayesian = MagicMock()
        mock_bayesian.is_fitted = True
        mock_bayesian.feature_names = ["vix", "yield_10y"]
        mock_bayesian.predict_single.return_value = 0.4
        model._bayesian_expert = mock_bayesian

        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )

        result = model.predict_full("AAPL", meta, macro_bayesian={"vix": 20.0})

        # XGBoost returns 0.7, Bayesian returns 0.4 → blend = 0.55
        expected = 0.5 * 0.7 + 0.5 * 0.4
        assert abs(result["probability"] - expected) < 1e-6

    def test_predict_full_without_bayesian_falls_back(self) -> None:
        """Without Bayesian expert, pure XGBoost output is used."""
        model = self._make_loaded_model()
        assert model._bayesian_expert is None

        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )

        result = model.predict_full("AAPL", meta)

        # XGBoost returns 0.7, no Bayesian → probability = 0.7
        assert abs(result["probability"] - 0.7) < 1e-6

    def test_bayesian_expert_exception_graceful(self) -> None:
        """If Bayesian expert raises, fall back to XGBoost only."""
        model = self._make_loaded_model()

        mock_bayesian = MagicMock()
        mock_bayesian.is_fitted = True
        mock_bayesian.feature_names = ["vix"]
        mock_bayesian.predict_single.side_effect = RuntimeError("posterior NaN")
        model._bayesian_expert = mock_bayesian

        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )

        result = model.predict_full("AAPL", meta)

        # Should fall back to XGBoost-only: 0.7
        assert abs(result["probability"] - 0.7) < 1e-6

    def test_bayesian_reads_macro_bayesian_not_macro(self) -> None:
        """Bayesian expert should read context['macro_bayesian'], not 'macro'."""
        model = self._make_loaded_model()

        mock_bayesian = MagicMock()
        mock_bayesian.is_fitted = True
        mock_bayesian.feature_names = ["vix"]
        mock_bayesian.predict_single.return_value = 0.5
        model._bayesian_expert = mock_bayesian

        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )

        # Pass macro as DataFrames (XGBoost format) and macro_bayesian as flat dict
        model.predict_full(
            "AAPL",
            meta,
            macro={"DGS10": "some_dataframe"},  # Should NOT be used by Bayesian
            macro_bayesian={"vix": 25.0},  # Should be used by Bayesian
        )

        # Bayesian expert should have been called with the flat dict
        call_args = mock_bayesian.predict_single.call_args
        assert call_args[0][0] == {"vix": 25.0}

    def test_bayesian_expert_unfitted_skipped(self) -> None:
        """If Bayesian expert exists but is_fitted=False, skip blending."""
        model = self._make_loaded_model()

        mock_bayesian = MagicMock()
        mock_bayesian.is_fitted = False
        model._bayesian_expert = mock_bayesian

        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )

        result = model.predict_full("AAPL", meta)
        assert abs(result["probability"] - 0.7) < 1e-6
        mock_bayesian.predict_single.assert_not_called()


class TestIsotonicDeadCodeRemoved:
    """D7: the never-fit/never-loaded _isotonic_cal calibration branch was
    removed. Regressor (LambdaRank) scores must pass through unchanged."""

    def test_no_isotonic_cal_attribute(self) -> None:
        """_isotonic_cal must not exist — it was dead code, now removed."""
        model = EquitiesPredictionModel()
        assert not hasattr(model, "_isotonic_cal")

    def _make_loaded_regressor_model(self) -> EquitiesPredictionModel:
        """Loaded model whose classifier is regressor-shaped (no predict_proba).

        ``is_regressor = not hasattr(self._classifier, "predict_proba")`` —
        a MagicMock(spec=["predict"]) has no predict_proba, so it's a regressor.
        """
        model = EquitiesPredictionModel()
        model._loaded = True
        model._feature_names = ["feat_a", "feat_b", "feat_c", "feat_d", "feat_e"]

        mock_classifier = MagicMock(spec=["predict"])  # no predict_proba -> regressor
        mock_classifier.predict.return_value = np.array([0.42])  # raw rank score in [0,1]
        model._classifier = mock_classifier

        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {
            "feat_a": 1.0,
            "feat_b": 2.0,
            "feat_c": 3.0,
            "feat_d": 4.0,
            "feat_e": 5.0,
        }
        model._feature_extractor = mock_extractor
        return model

    def test_regressor_raw_score_passes_through(self) -> None:
        """LambdaRank raw scores pass through with no isotonic/beta transform."""
        model = self._make_loaded_regressor_model()
        meta = ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id="AAPL",
            extra={"ticker": "AAPL"},
        )
        result = model.predict_full("AAPL", meta)
        # raw 0.42 is within the [0.01, 0.99] clip and gets no calibration.
        assert abs(result["probability"] - 0.42) < 1e-6

"""Tests for EquitiesPredictionModel."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.equities.model import EquitiesPredictionModel, _normal_cdf


# ------------------------------------------------------------------ #
#  _normal_cdf helper                                                 #
# ------------------------------------------------------------------ #


class TestNormalCdf:
    def test_standard_normal_at_zero(self) -> None:
        assert abs(_normal_cdf(0.0) - 0.5) < 1e-10

    def test_standard_normal_large_positive(self) -> None:
        assert _normal_cdf(5.0) > 0.999

    def test_standard_normal_large_negative(self) -> None:
        assert _normal_cdf(-5.0) < 0.001

    def test_with_loc_and_scale(self) -> None:
        # Phi((10 - 10) / 2) = Phi(0) = 0.5
        assert abs(_normal_cdf(10.0, loc=10.0, scale=2.0) - 0.5) < 1e-10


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
            domain="equities", contract_type="outperformance",
            raw_id="AAPL", extra={"ticker": "AAPL"},
        )
        assert model.predict("AAPL", meta) == 0.5

    def test_predict_full_returns_zero_confidence_when_unloaded(self) -> None:
        model = EquitiesPredictionModel()
        meta = ContractMetadata(
            domain="equities", contract_type="outperformance",
            raw_id="AAPL", extra={"ticker": "AAPL"},
        )
        result = model.predict_full("AAPL", meta)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0


# ------------------------------------------------------------------ #
#  _extract_features passes all params                                #
# ------------------------------------------------------------------ #


class TestExtractFeatures:
    def test_passes_all_11_params_to_extractor(self) -> None:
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
            "news_signals": "news_data",
            "institutional_signals": "inst_data",
            "short_interest_signals": "short_data",
            "estimates_data": "est_data",
            "options_flow": "opt_data",
            "congressional_signals": "cong_data",
        }

        result = model._extract_features("AAPL", context)

        mock_extractor.extract.assert_called_once_with(
            prices="prices_data",
            fundamentals="fund_data",
            llm_analysis="llm_data",
            insider_signals="insider_data",
            macro="macro_data",
            news_signals="news_data",
            institutional_signals="inst_data",
            short_interest_signals="short_data",
            estimates_data="est_data",
            options_flow="opt_data",
            congressional_signals="cong_data",
        )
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
        assert call_kwargs["news_signals"] is None
        assert call_kwargs["institutional_signals"] is None
        assert call_kwargs["short_interest_signals"] is None
        assert call_kwargs["estimates_data"] is None
        assert call_kwargs["options_flow"] is None
        assert call_kwargs["congressional_signals"] is None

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

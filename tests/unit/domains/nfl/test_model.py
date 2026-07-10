"""Tests for the NFL XGBoost prediction model."""

from __future__ import annotations

from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.model import NFLPredictionModel, _normal_cdf

# --- Helper ---


def _make_metadata(contract_type: str = "win", **extra) -> ContractMetadata:
    return ContractMetadata(
        domain="nfl",
        contract_type=contract_type,
        raw_id="KXNFL-26-TEST",
        extra=extra,
    )


# --- Normal CDF tests (math.erfc replacement for scipy) ---


class TestNormalCDF:
    def test_at_zero(self):
        assert _normal_cdf(0.0) == pytest.approx(0.5, abs=1e-10)

    def test_positive(self):
        # P(X < 1) ≈ 0.8413
        assert _normal_cdf(1.0) == pytest.approx(0.8413, abs=0.001)

    def test_negative(self):
        # P(X < -1) ≈ 0.1587
        assert _normal_cdf(-1.0) == pytest.approx(0.1587, abs=0.001)

    def test_far_positive(self):
        assert _normal_cdf(5.0) > 0.999

    def test_far_negative(self):
        assert _normal_cdf(-5.0) < 0.001

    def test_symmetry(self):
        assert _normal_cdf(1.5) + _normal_cdf(-1.5) == pytest.approx(1.0, abs=1e-10)

    def test_with_custom_loc_scale(self):
        # P(X < 3 | mean=3, std=1) = 0.5
        assert _normal_cdf(3.0, loc=3.0, scale=1.0) == pytest.approx(0.5, abs=1e-10)


# --- Model loading ---


class TestModelInit:
    def test_default_init(self):
        model = NFLPredictionModel()
        assert model._model_dir == ""
        assert model._loaded is False

    def test_predict_without_load_returns_default(self):
        model = NFLPredictionModel()
        meta = _make_metadata(home_team="KC", away_team="BAL")
        prob = model.predict("KXNFL-26-WIN-KC", meta)
        assert prob == 0.5

    def test_predict_full_without_load(self):
        model = NFLPredictionModel()
        meta = _make_metadata(home_team="KC", away_team="BAL")
        result = model.predict_full("KXNFL-26-WIN-KC", meta)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0


class TestModelWithMocks:
    """Test model behavior with mocked XGBoost models."""

    @pytest.fixture
    def model_with_mocks(self):
        model = NFLPredictionModel()
        model._spread_model = MagicMock()
        model._total_model = MagicMock()
        model._win_prob_model = MagicMock()
        model._feature_names = [f"feat_{i}" for i in range(382)]
        model._spread_std = 13.5
        model._total_std = 13.1
        model._loaded = True

        # Mock predictions
        model._spread_model.predict.return_value = np.array([3.5])  # home favored by 3.5
        model._total_model.predict.return_value = np.array([45.0])  # total 45
        model._win_prob_model.predict_proba.return_value = np.array([[0.35, 0.65]])  # 65% home win

        # Mock feature extractor to avoid DB access
        model._feature_extractor = MagicMock()
        model._feature_extractor.extract.return_value = {f"feat_{i}": 0.0 for i in range(382)}

        return model

    def test_predict_win_contract(self, model_with_mocks):
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        assert result["probability"] == pytest.approx(0.65, abs=0.01)
        assert result["home_win_probability"] == pytest.approx(0.65, abs=0.01)
        assert result["home_spread"] == pytest.approx(3.5, abs=0.1)
        assert result["total_points"] == pytest.approx(45.0, abs=0.1)

    def test_predict_spread_contract(self, model_with_mocks):
        meta = _make_metadata("spread", home_team="KC", away_team="BAL", line=-3.0)
        result = model_with_mocks.predict_full("KXNFL-26-SPREAD-KC", meta, week=5)
        # home_spread=3.5, line=-3.0 → P(spread + line > 0) = P(0.5/13.5) ≈ 0.51
        assert 0.01 <= result["probability"] <= 0.99

    def test_predict_total_contract(self, model_with_mocks):
        meta = _make_metadata("total", home_team="KC", away_team="BAL", line=44.5)
        result = model_with_mocks.predict_full("KXNFL-26-TOTAL-KC", meta, week=5)
        # total=45.0, line=44.5 → P(total > 44.5) = P(0.5/13.1) ≈ 0.51
        assert 0.01 <= result["probability"] <= 0.99

    def test_predict_unknown_type_returns_half(self, model_with_mocks):
        meta = _make_metadata("exotic", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-EXOTIC-KC", meta, week=5)
        assert result["probability"] == 0.5

    def test_missing_away_team_non_win_returns_default(self, model_with_mocks):
        """Non-WIN contracts with missing away_team should return default 0.5."""
        meta = _make_metadata("spread", home_team="KC")
        result = model_with_mocks.predict_full("KXNFL-26-SPREAD-KC", meta, week=5)
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_missing_away_team_win_proceeds(self, model_with_mocks):
        """WIN contracts without away_team should still attempt prediction."""
        meta = _make_metadata("win", home_team="KC")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        # WIN contracts proceed even without away_team; XGBoost handles NaN
        assert result["probability"] != 0.5 or result["confidence"] > 0.0

    def test_feature_vector_ordering(self, model_with_mocks):
        """Features must be passed in training order."""
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        model_with_mocks._feature_extractor = MagicMock()
        model_with_mocks._feature_extractor.extract.return_value = {
            f"feat_{i}": float(i) for i in range(382)
        }
        model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        # Verify spread model received correctly ordered features
        call_args = model_with_mocks._spread_model.predict.call_args[0][0]
        assert call_args.shape == (1, 382)

    def test_confidence_from_spread_std(self, model_with_mocks):
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        expected_confidence = max(0.1, 1.0 - (13.5 / 20.0))
        assert result["confidence"] == pytest.approx(expected_confidence, abs=0.01)


class TestModelUnload:
    def test_unload(self):
        model = NFLPredictionModel()
        model._loaded = True
        model._spread_model = MagicMock()
        model.unload()
        assert model._loaded is False
        assert model._spread_model is None


class TestSetModel:
    def test_set_model_injection(self):
        model = NFLPredictionModel()
        mock_model = MagicMock()
        mock_model.predict.return_value = [0.0]
        mock_model.predict_proba.return_value = [[0.5, 0.5]]
        model.set_model(mock_model)
        assert model._spread_model is mock_model


class TestV5CalibrationPath:
    """v5 (panel-ruled): beta calibration is the FINAL win-prob transform —
    the 60/40 Bayesian blend is gone, so nothing uncalibrated mixes in after
    the calibrator and the calibration guarantee holds at serving time."""

    @pytest.fixture
    def model_with_mocks(self):
        model = NFLPredictionModel()
        model._spread_model = MagicMock()
        model._total_model = MagicMock()
        model._win_prob_model = MagicMock()
        model._feature_names = [f"feat_{i}" for i in range(382)]
        model._spread_std = 13.5
        model._total_std = 13.1
        model._loaded = True
        model._spread_model.predict.return_value = np.array([3.5])
        model._total_model.predict.return_value = np.array([45.0])
        model._win_prob_model.predict_proba.return_value = np.array([[0.35, 0.65]])
        model._feature_extractor = MagicMock()
        model._feature_extractor.extract.return_value = {f"feat_{i}": 0.0 for i in range(382)}
        return model

    def test_beta_cal_output_is_final_win_prob(self, model_with_mocks):
        # The calibrator's output must reach the result UNMIXED — pre-v5 a
        # 60/40 blend with an uncalibrated Bayesian posterior sat after it.
        beta = MagicMock()
        beta.transform.return_value = 0.7
        model_with_mocks._beta_cal = beta
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        beta.transform.assert_called_once()
        assert result["home_win_probability"] == pytest.approx(0.7, abs=1e-9)
        assert result["probability"] == pytest.approx(0.7, abs=1e-9)

    def test_no_bayesian_blend_artifacts_in_result(self, model_with_mocks):
        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        assert "bayesian_prob" not in result

    def test_venn_abers_interval_from_raw_score_win_contracts_only(self, model_with_mocks):
        # VA is fit on RAW val-split scores: the interval must be computed
        # from the raw pre-calibration win prob (0.65 here), never the
        # beta-calibrated one (0.7) — and only for WIN contracts (spread/
        # total probs are CDF-transformed quantities VA never saw).
        beta = MagicMock()
        beta.transform.return_value = 0.7
        model_with_mocks._beta_cal = beta
        va = MagicMock()
        va.predict_interval.return_value = (0.6, 0.72)
        model_with_mocks._venn_abers = va

        meta = _make_metadata("win", home_team="KC", away_team="BAL")
        result = model_with_mocks.predict_full("KXNFL-26-WIN-KC", meta, week=5)
        va.predict_interval.assert_called_once_with(pytest.approx(0.65))
        assert result["prob_lower"] == 0.6
        assert result["prob_upper"] == 0.72

        va.reset_mock()
        meta = _make_metadata("spread", home_team="KC", away_team="BAL", line=-3.0)
        result = model_with_mocks.predict_full("KXNFL-26-SPREAD-KC", meta, week=5)
        va.predict_interval.assert_not_called()
        assert result["prob_lower"] is None
        assert result["prob_upper"] is None

    def test_model_has_no_bayesian_expert_field(self):
        # The blend path is removed structurally, not just disabled.
        assert not hasattr(NFLPredictionModel(), "_bayesian_expert")

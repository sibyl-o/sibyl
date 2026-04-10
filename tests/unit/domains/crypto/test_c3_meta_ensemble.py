"""Tests for Phase 3: Meta-labeling classifier + ensemble diversification.

Phase 3A: MetaLabeler (domain-agnostic 2nd-level classifier)
Phase 3B: BaseLearner (diverse ensemble: XGBoost + LightGBM + CatBoost)
"""

from __future__ import annotations

import json
import math
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

# ---------------------------------------------------------------------------
# Phase 3A: MetaLabeler
# ---------------------------------------------------------------------------


class TestMetaLabelerImport:
    def test_importable(self):
        from sibyl.learning.meta_labeler import MetaLabeler

        assert MetaLabeler is not None

    def test_in_learning_init(self):
        from sibyl.learning import MetaLabeler

        assert MetaLabeler is not None

    def test_feature_names_constant(self):
        from sibyl.learning.meta_labeler import _META_FEATURE_NAMES

        assert len(_META_FEATURE_NAMES) == 12
        assert "model_confidence" in _META_FEATURE_NAMES
        assert "edge_magnitude" in _META_FEATURE_NAMES
        assert "market_price_cents" in _META_FEATURE_NAMES

    def test_default_params(self):
        from sibyl.learning.meta_labeler import MetaLabeler

        ml = MetaLabeler()
        assert ml.fitted is False
        assert len(ml.feature_names) == 12

    def test_custom_params(self):
        from sibyl.learning.meta_labeler import MetaLabeler

        ml = MetaLabeler(n_estimators=50, max_depth=2, random_state=99)
        assert ml._n_estimators == 50
        assert ml._max_depth == 2
        assert ml._random_state == 99


class TestMetaFeatureExtraction:
    """Test extract_meta_features with various model output dicts."""

    def test_crypto_full_output(self):
        from sibyl.learning.meta_labeler import MetaLabeler

        full_output = {
            "probability": 0.72,
            "prob_lower": 0.65,
            "prob_upper": 0.80,
            "ensemble_std": 0.03,
            "vol": 0.65,
            "hmm_regime": 0.0,
            "funding_rate": 0.0005,
            "tte_years": 0.0192,
            "spot": 100_000,
            "strike": 97_000,
        }
        features = MetaLabeler.extract_meta_features(full_output, 60)

        assert features["model_confidence"] == pytest.approx(0.44, abs=0.01)
        assert features["edge_magnitude"] == pytest.approx(12.0, abs=0.1)
        assert features["prob_lower"] == 0.65
        assert features["prob_upper"] == 0.80
        assert features["interval_width"] == pytest.approx(0.15)
        assert features["ensemble_std"] == 0.03
        assert features["vol"] == 0.65
        assert features["hmm_regime"] == 0.0
        assert features["funding_rate"] == 0.0005
        assert features["tte_days"] == pytest.approx(7.01, abs=0.1)
        assert features["market_price_cents"] == 60.0
        assert features["spot_strike_ratio"] == pytest.approx(1.0309, abs=0.001)

    def test_minimal_output_nan_fill(self):
        """Missing keys should yield NaN, not crash."""
        from sibyl.learning.meta_labeler import MetaLabeler

        features = MetaLabeler.extract_meta_features({"probability": 0.5}, 50)

        assert features["model_confidence"] == 0.0
        assert features["edge_magnitude"] == 0.0
        assert math.isnan(features["prob_lower"])
        assert math.isnan(features["prob_upper"])
        assert math.isnan(features["interval_width"])
        assert math.isnan(features["ensemble_std"])
        assert math.isnan(features["vol"])
        assert math.isnan(features["hmm_regime"])
        assert math.isnan(features["funding_rate"])
        assert math.isnan(features["tte_days"])
        assert features["market_price_cents"] == 50.0

    def test_zero_strike_nan(self):
        """spot_strike_ratio should be NaN when strike is 0."""
        from sibyl.learning.meta_labeler import MetaLabeler

        features = MetaLabeler.extract_meta_features(
            {"probability": 0.6, "spot": 100, "strike": 0},
            60,
        )
        assert math.isnan(features["spot_strike_ratio"])

    def test_nfl_output_works(self):
        """MetaLabeler should work with NFL-style output (domain-agnostic)."""
        from sibyl.learning.meta_labeler import MetaLabeler

        nfl_output = {
            "probability": 0.65,
            "home_win_probability": 0.65,
            "home_spread": -3.5,
            "spread_std": 13.5,
        }
        features = MetaLabeler.extract_meta_features(nfl_output, 55)
        assert features["model_confidence"] == pytest.approx(0.30)
        assert features["edge_magnitude"] == pytest.approx(10.0, abs=0.1)
        # NFL doesn't have ensemble_std etc, should be NaN
        assert math.isnan(features["ensemble_std"])

    def test_returns_all_feature_names(self):
        from sibyl.learning.meta_labeler import _META_FEATURE_NAMES, MetaLabeler

        features = MetaLabeler.extract_meta_features({"probability": 0.5}, 50)
        assert set(features.keys()) == set(_META_FEATURE_NAMES)

    def test_edge_magnitude_direction_agnostic(self):
        """Edge is absolute difference, regardless of direction."""
        from sibyl.learning.meta_labeler import MetaLabeler

        # Model says 70%, market says 80% → edge = 10
        f1 = MetaLabeler.extract_meta_features({"probability": 0.70}, 80)
        # Model says 80%, market says 70% → edge = 10
        f2 = MetaLabeler.extract_meta_features({"probability": 0.80}, 70)
        assert f1["edge_magnitude"] == f2["edge_magnitude"]

    def test_only_one_interval_bound(self):
        """If only one bound is present, interval_width should be NaN."""
        from sibyl.learning.meta_labeler import MetaLabeler

        features = MetaLabeler.extract_meta_features(
            {"probability": 0.5, "prob_lower": 0.4},
            50,
        )
        assert math.isnan(features["interval_width"])
        assert features["prob_lower"] == 0.4
        assert math.isnan(features["prob_upper"])


class TestMetaLabelerUnfitted:
    def test_predict_raises_when_unfitted(self):
        from sibyl.learning.meta_labeler import MetaLabeler

        ml = MetaLabeler()
        with pytest.raises(RuntimeError, match="not been fitted"):
            ml.predict_proba({"model_confidence": 0.5})

    def test_save_raises_when_unfitted(self):
        from sibyl.learning.meta_labeler import MetaLabeler

        ml = MetaLabeler()
        with pytest.raises(RuntimeError, match="unfitted"):
            ml.save("/tmp/test_ml.json")


class TestMetaLabelerFitPredict:
    """Test fit + predict with mock XGBoost."""

    def test_fit_and_predict(self):
        """Full round-trip: fit on synthetic data → predict."""
        import pandas as pd

        from sibyl.learning.meta_labeler import MetaLabeler

        # Create fake training data
        rng = np.random.default_rng(42)
        n = 100
        data = {
            "model_confidence": rng.uniform(0, 1, n),
            "edge_magnitude": rng.uniform(0, 30, n),
            "prob_lower": rng.uniform(0.3, 0.6, n),
            "prob_upper": rng.uniform(0.6, 0.9, n),
            "interval_width": rng.uniform(0.1, 0.4, n),
            "ensemble_std": rng.uniform(0.01, 0.1, n),
            "vol": rng.uniform(0.3, 1.0, n),
            "hmm_regime": rng.choice([0, 1, 2], n).astype(float),
            "funding_rate": rng.uniform(-0.001, 0.001, n),
            "tte_days": rng.uniform(1, 30, n),
            "market_price_cents": rng.uniform(20, 80, n),
            "spot_strike_ratio": rng.uniform(0.9, 1.1, n),
        }
        df = pd.DataFrame(data)
        labels = rng.integers(0, 2, n)

        ml = MetaLabeler(n_estimators=10, max_depth=2)
        ml.fit(df, labels)
        assert ml.fitted is True

        # Predict on a single sample
        features = MetaLabeler.extract_meta_features(
            {
                "probability": 0.72,
                "prob_lower": 0.65,
                "prob_upper": 0.80,
                "ensemble_std": 0.03,
                "vol": 0.65,
                "tte_years": 0.02,
                "spot": 100_000,
                "strike": 97_000,
            },
            60,
        )
        prob = ml.predict_proba(features)
        assert 0.0 <= prob <= 1.0

    def test_fit_with_missing_columns(self):
        """DataFrame missing some columns → should fill with NaN, not crash."""
        import pandas as pd

        from sibyl.learning.meta_labeler import MetaLabeler

        rng = np.random.default_rng(42)
        n = 50
        df = pd.DataFrame(
            {
                "model_confidence": rng.uniform(0, 1, n),
                "edge_magnitude": rng.uniform(0, 30, n),
                # Missing all other columns
            }
        )
        labels = rng.integers(0, 2, n)

        ml = MetaLabeler(n_estimators=5, max_depth=2)
        ml.fit(df, labels)
        assert ml.fitted is True


class TestMetaLabelerSaveLoad:
    def test_save_load_roundtrip(self, tmp_path):
        """Save → load → predict should produce same result."""
        import pandas as pd

        from sibyl.learning.meta_labeler import MetaLabeler

        rng = np.random.default_rng(42)
        n = 50
        data = {name: rng.uniform(0, 1, n) for name in MetaLabeler().feature_names}
        df = pd.DataFrame(data)
        labels = rng.integers(0, 2, n)

        ml = MetaLabeler(n_estimators=10, max_depth=2)
        ml.fit(df, labels)

        # Predict before save
        test_features = {name: 0.5 for name in ml.feature_names}
        prob_before = ml.predict_proba(test_features)

        # Save and load
        save_path = tmp_path / "meta_labeler.json"
        ml.save(save_path)
        assert save_path.exists()
        assert (tmp_path / "meta_labeler_meta.json").exists()

        loaded = MetaLabeler.load(save_path)
        prob_after = loaded.predict_proba(test_features)

        assert prob_before == pytest.approx(prob_after, abs=1e-6)
        assert loaded.fitted is True
        assert loaded.feature_names == ml.feature_names

    def test_save_creates_two_files(self, tmp_path):
        """save() should create model JSON + metadata JSON."""
        import pandas as pd

        from sibyl.learning.meta_labeler import MetaLabeler

        rng = np.random.default_rng(42)
        n = 30
        data = {name: rng.uniform(0, 1, n) for name in MetaLabeler().feature_names}
        df = pd.DataFrame(data)
        labels = rng.integers(0, 2, n)

        ml = MetaLabeler(n_estimators=5, max_depth=2, random_state=99)
        ml.fit(df, labels)
        ml.save(tmp_path / "test.json")

        # Check metadata file
        meta = json.loads((tmp_path / "test_meta.json").read_text())
        assert meta["n_estimators"] == 5
        assert meta["max_depth"] == 2
        assert meta["random_state"] == 99
        assert len(meta["feature_names"]) == 12

    def test_load_missing_file_raises(self, tmp_path):
        from sibyl.learning.meta_labeler import MetaLabeler

        with pytest.raises(FileNotFoundError):
            MetaLabeler.load(tmp_path / "nonexistent.json")


# ---------------------------------------------------------------------------
# Phase 3A: DirectionalStrategy meta-labeling integration
# ---------------------------------------------------------------------------


class TestComputeMetaProb:
    """Test _compute_meta_prob in DirectionalStrategy."""

    def test_no_classifier_returns_1(self):
        from sibyl.trading.directional import DirectionalStrategy

        strategy = DirectionalStrategy()
        result = strategy._compute_meta_prob({"probability": 0.7}, 60)
        assert result == 1.0

    def test_meta_labeler_interface(self):
        """MetaLabeler-style classifier (has extract_meta_features)."""
        from sibyl.trading.directional import DirectionalStrategy

        mock_classifier = MagicMock()
        mock_classifier.extract_meta_features.return_value = {"model_confidence": 0.5}
        mock_classifier.predict_proba.return_value = 0.75

        strategy = DirectionalStrategy(meta_classifier=mock_classifier)
        result = strategy._compute_meta_prob({"probability": 0.7}, 60)

        assert result == 0.75
        mock_classifier.extract_meta_features.assert_called_once()
        mock_classifier.predict_proba.assert_called_once()

    def test_legacy_nfl_interface(self):
        """Legacy classifier (has compute_meta_features_from_prediction)."""
        from sibyl.trading.directional import DirectionalStrategy

        mock_classifier = MagicMock(
            spec=[
                "compute_meta_features_from_prediction",
                "predict_probability",
            ]
        )
        mock_classifier.predict_probability.return_value = 0.8

        strategy = DirectionalStrategy(meta_classifier=mock_classifier)
        result = strategy._compute_meta_prob(
            {"home_win_probability": 0.65, "home_spread": -3},
            55,
        )

        assert result == 0.8
        mock_classifier.compute_meta_features_from_prediction.assert_called_once()

    def test_exception_returns_1(self):
        """Any exception should return 0.0 (conservative — blocks signal)."""
        from sibyl.trading.directional import DirectionalStrategy

        mock_classifier = MagicMock()
        mock_classifier.extract_meta_features.side_effect = ValueError("boom")

        strategy = DirectionalStrategy(meta_classifier=mock_classifier)
        result = strategy._compute_meta_prob({"probability": 0.7}, 60)
        assert result == 0.0


# ---------------------------------------------------------------------------
# Phase 3A: Crypto model meta-labeler loading
# ---------------------------------------------------------------------------


class TestCryptoModelMetaLabeler:
    def test_meta_labeler_none_by_default(self):
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        model.load()
        assert model.meta_labeler is None

    def test_meta_labeler_property_exists(self):
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        assert hasattr(model, "meta_labeler")

    def test_unload_clears_meta_labeler(self):
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        model._meta_labeler = "fake"
        model.unload()
        assert model._meta_labeler is None


# ---------------------------------------------------------------------------
# Phase 3B: BaseLearner
# ---------------------------------------------------------------------------


class TestBaseLearnerImport:
    def test_importable(self):
        from sibyl.learning.ensemble_base import BaseLearner

        assert BaseLearner is not None

    def test_in_learning_init(self):
        from sibyl.learning import BaseLearner

        assert BaseLearner is not None

    def test_lgb_wrapper_importable(self):
        from sibyl.learning.ensemble_base import _LGBWrapper

        assert _LGBWrapper is not None


class TestBaseLearnerProperties:
    def test_learner_type(self):
        from sibyl.learning.ensemble_base import BaseLearner

        mock_model = MagicMock()
        bl = BaseLearner(mock_model, "xgboost", 42)
        assert bl.learner_type == "xgboost"
        assert bl.seed == 42

    def test_predict_proba_delegates(self):
        from sibyl.learning.ensemble_base import BaseLearner

        mock_model = MagicMock()
        mock_model.predict_proba.return_value = np.array([[0.3, 0.7]])
        bl = BaseLearner(mock_model, "xgboost", 42)
        result = bl.predict_proba(np.array([[1.0, 2.0]]))
        assert result[0, 1] == 0.7
        mock_model.predict_proba.assert_called_once()


class TestBaseLearnerSaveLoad:
    def test_xgboost_save_creates_meta_json(self, tmp_path):
        """save() should write a .meta.json sidecar."""
        from sibyl.learning.ensemble_base import BaseLearner

        mock_model = MagicMock()
        bl = BaseLearner(mock_model, "xgboost", 43)
        save_path = tmp_path / "model_seed_43.json"
        bl.save(save_path)

        meta_path = save_path.with_suffix(".meta.json")
        assert meta_path.exists()
        meta = json.loads(meta_path.read_text())
        assert meta["learner_type"] == "xgboost"
        assert meta["seed"] == 43
        mock_model.save_model.assert_called_once()

    def test_lightgbm_save_uses_booster(self, tmp_path):
        from sibyl.learning.ensemble_base import BaseLearner

        mock_model = MagicMock()
        mock_model.booster_ = MagicMock()
        bl = BaseLearner(mock_model, "lightgbm", 45)
        save_path = tmp_path / "model_seed_45.json"
        bl.save(save_path)
        mock_model.booster_.save_model.assert_called_once()

    def test_catboost_save(self, tmp_path):
        from sibyl.learning.ensemble_base import BaseLearner

        mock_model = MagicMock()
        bl = BaseLearner(mock_model, "catboost", 46)
        save_path = tmp_path / "model_seed_46.json"
        bl.save(save_path)
        mock_model.save_model.assert_called_once()

    def test_load_xgboost_with_meta(self, tmp_path):
        """Load XGBoost model from file with .meta.json."""
        from sibyl.learning.ensemble_base import BaseLearner

        model_path = tmp_path / "model.json"
        meta_path = model_path.with_suffix(".meta.json")
        model_path.write_text("{}")  # Dummy file
        meta_path.write_text(json.dumps({"learner_type": "xgboost", "seed": 43}))

        with patch("xgboost.XGBClassifier") as mock_cls:
            mock_instance = MagicMock()
            mock_cls.return_value = mock_instance
            learner = BaseLearner.load(model_path)

        assert learner.learner_type == "xgboost"
        assert learner.seed == 43
        mock_instance.load_model.assert_called_once()

    def test_load_fallback_no_meta(self, tmp_path):
        """Without .meta.json, defaults to xgboost seed 0."""
        from sibyl.learning.ensemble_base import BaseLearner

        model_path = tmp_path / "model.json"
        model_path.write_text("{}")  # Dummy file

        with patch("xgboost.XGBClassifier") as mock_cls:
            mock_instance = MagicMock()
            mock_cls.return_value = mock_instance
            learner = BaseLearner.load(model_path)

        assert learner.learner_type == "xgboost"
        assert learner.seed == 0

    def test_load_unknown_type_raises(self, tmp_path):
        from sibyl.learning.ensemble_base import BaseLearner

        model_path = tmp_path / "model.json"
        meta_path = model_path.with_suffix(".meta.json")
        model_path.write_text("{}")
        meta_path.write_text(json.dumps({"learner_type": "tensorflow", "seed": 99}))

        with pytest.raises(ValueError, match="Unknown learner type"):
            BaseLearner.load(model_path)


class TestLGBWrapper:
    def test_predict_proba_shape(self):
        from sibyl.learning.ensemble_base import _LGBWrapper

        mock_booster = MagicMock()
        mock_booster.predict.return_value = np.array([0.3, 0.7, 0.5])
        wrapper = _LGBWrapper(mock_booster)
        result = wrapper.predict_proba(np.array([[1], [2], [3]]))
        assert result.shape == (3, 2)
        assert result[0, 0] == pytest.approx(0.7)
        assert result[0, 1] == pytest.approx(0.3)
        assert result[1, 1] == pytest.approx(0.7)


# ---------------------------------------------------------------------------
# Phase 3B: Ensemble diversification in trainer
# ---------------------------------------------------------------------------


class TestTrainerEnsembleDiversity:
    """Test that the trainer creates diverse ensemble members."""

    def test_trainer_imports_base_learner(self):
        """BaseLearner is imported in trainer ensemble block."""
        from sibyl.learning.ensemble_base import BaseLearner

        assert BaseLearner is not None

    def test_save_model_accepts_ensemble_learners(self):
        """_save_model accepts the new ensemble_learners parameter."""
        import inspect

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        sig = inspect.signature(CryptoModelTrainer._save_model)
        assert "ensemble_learners" in sig.parameters

    def test_save_model_accepts_meta_labeler(self):
        """_save_model accepts the meta_labeler parameter."""
        import inspect

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        sig = inspect.signature(CryptoModelTrainer._save_model)
        assert "meta_labeler" in sig.parameters

    def test_save_model_no_ensemble_models_param(self):
        """Old ensemble_models parameter should be replaced."""
        import inspect

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        sig = inspect.signature(CryptoModelTrainer._save_model)
        assert "ensemble_models" not in sig.parameters


class TestCryptoModelEnsembleLoading:
    """Test model.py handles diverse ensemble loading."""

    def test_loads_with_meta_json(self, tmp_path):
        """Model loads BaseLearner when .meta.json exists."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        # Create a model directory with meta.json sidecars
        model_dir = tmp_path / "model"
        model_dir.mkdir()

        # Primary model.json + features.json required for ML loading path
        (model_dir / "model.json").write_text("{}")
        features = [f"feat_{i}" for i in range(80)]
        (model_dir / "features.json").write_text(json.dumps(features))

        # Create mock xgboost model files with meta sidecars
        for seed in [42, 43, 44]:
            (model_dir / f"model_seed_{seed}.json").write_text("{}")
            (model_dir / f"model_seed_{seed}.meta.json").write_text(
                json.dumps({"learner_type": "xgboost", "seed": seed})
            )

        model = CryptoPredictionModel(model_dir=str(model_dir))

        with patch("xgboost.XGBClassifier") as mock_cls:
            mock_instance = MagicMock()
            mock_instance.predict_proba.return_value = np.array([[0.3, 0.7]])
            mock_cls.return_value = mock_instance
            model.load()

        # Should have loaded 3 ensemble members
        assert len(model._ensemble_models) == 3

    def test_backward_compat_no_meta_json(self, tmp_path):
        """Model falls back to raw XGBoost when no .meta.json."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model_dir = tmp_path / "model"
        model_dir.mkdir()
        # Primary model.json + features.json required for ML loading path
        (model_dir / "model.json").write_text("{}")
        features = [f"feat_{i}" for i in range(80)]
        (model_dir / "features.json").write_text(json.dumps(features))

        # Create model files WITHOUT meta.json (old format)
        for seed in [42, 43]:
            (model_dir / f"model_seed_{seed}.json").write_text("{}")

        model = CryptoPredictionModel(model_dir=str(model_dir))

        with patch("xgboost.XGBClassifier") as mock_cls:
            mock_instance = MagicMock()
            mock_cls.return_value = mock_instance
            model.load()

        assert len(model._ensemble_models) == 2


# ---------------------------------------------------------------------------
# Phase 3B: pyproject.toml extras
# ---------------------------------------------------------------------------


class TestCryptoMLExtras:
    def test_crypto_ml_includes_lightgbm(self):
        import tomllib

        with open("pyproject.toml", "rb") as f:
            config = tomllib.load(f)
        crypto_ml = config["project"]["optional-dependencies"]["crypto-ml"]
        assert any("lightgbm" in dep for dep in crypto_ml)

    def test_crypto_ml_includes_catboost(self):
        import tomllib

        with open("pyproject.toml", "rb") as f:
            config = tomllib.load(f)
        crypto_ml = config["project"]["optional-dependencies"]["crypto-ml"]
        assert any("catboost" in dep for dep in crypto_ml)

    def test_crypto_ml_still_has_hmmlearn(self):
        import tomllib

        with open("pyproject.toml", "rb") as f:
            config = tomllib.load(f)
        crypto_ml = config["project"]["optional-dependencies"]["crypto-ml"]
        assert any("hmmlearn" in dep for dep in crypto_ml)


# ---------------------------------------------------------------------------
# Phase 3: Integration
# ---------------------------------------------------------------------------


class TestPhase3Integration:
    """Cross-cutting integration tests."""

    def test_meta_labeler_with_base_learner_output(self):
        """MetaLabeler works with ensemble output that includes ensemble_std."""
        from sibyl.learning.meta_labeler import MetaLabeler

        # Simulate ensemble output with diverse learners
        full_output = {
            "probability": 0.68,
            "prob_lower": 0.62,
            "prob_upper": 0.75,
            "ensemble_std": 0.045,  # Higher std from diverse ensemble
            "ensemble_uncertainty": 0.045,
            "vol": 0.72,
            "hmm_regime": 1.0,
            "tte_years": 0.0137,
            "spot": 98_000,
            "strike": 95_000,
        }
        features = MetaLabeler.extract_meta_features(full_output, 55)

        # Verify all features extracted
        assert len(features) == 12
        assert all(not math.isnan(v) for k, v in features.items() if k not in ("funding_rate",))
        # funding_rate not in this output → NaN
        assert math.isnan(features["funding_rate"])

    def test_all_new_exports_available(self):
        """Both MetaLabeler and BaseLearner exported from learning."""
        from sibyl.learning import BaseLearner, MetaLabeler

        assert MetaLabeler is not None
        assert BaseLearner is not None

    def test_meta_labeler_feature_count_stable(self):
        """12 meta-features is the contract."""
        from sibyl.learning.meta_labeler import _META_FEATURE_NAMES

        assert len(_META_FEATURE_NAMES) == 12

    def test_base_learner_types(self):
        """Three learner types supported."""
        from sibyl.learning.ensemble_base import BaseLearner

        for ltype in ("xgboost", "lightgbm", "catboost"):
            bl = BaseLearner(MagicMock(), ltype, 42)
            assert bl.learner_type == ltype

    def test_trainer_save_model_accepts_all_new_params(self):
        """_save_model has both ensemble_learners and meta_labeler."""
        import inspect

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        sig = inspect.signature(CryptoModelTrainer._save_model)
        params = list(sig.parameters.keys())
        assert "ensemble_learners" in params
        assert "meta_labeler" in params

    def test_crypto_model_has_meta_labeler_property(self):
        """CryptoPredictionModel exposes meta_labeler for factory injection."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        assert hasattr(model, "meta_labeler")

    def test_directional_strategy_meta_classifier_slot(self):
        """DirectionalStrategy accepts meta_classifier injection."""
        from sibyl.trading.directional import DirectionalStrategy

        mock_mc = MagicMock()
        strategy = DirectionalStrategy(meta_classifier=mock_mc)
        assert strategy._meta_classifier is mock_mc

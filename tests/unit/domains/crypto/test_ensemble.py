"""Tests for 5-seed deep ensemble in crypto and NFL models."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np

from sibyl.domains.base import ContractMetadata

# -- Crypto ensemble tests ---------------------------------------------------


class TestCryptoEnsemble:
    """Crypto model ensemble prediction tests."""

    def _make_metadata(self) -> ContractMetadata:
        return ContractMetadata(
            domain="crypto",
            contract_type="price_above",
            raw_id="KXBTC-260215-T95000",
            extra={
                "asset": "BTC",
                "strike": 95000,
                "expiry_year": 2026,
                "expiry_month": 2,
                "expiry_day": 15,
            },
        )

    def test_ensemble_loads_all_seeds(self, tmp_path: Path) -> None:
        """Model loads 5 seed files when present."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        # Create model dir with features and 5 seed files
        model_dir = tmp_path / "crypto_model"
        model_dir.mkdir()
        (model_dir / "features.json").write_text(json.dumps(["f1", "f2"]))

        # Create a mock XGBoost model and save it
        import xgboost as xgb

        m = xgb.XGBClassifier(n_estimators=2, max_depth=2, random_state=42)
        X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0], [7.0, 8.0]])
        y = np.array([0, 1, 0, 1])
        m.fit(X, y)

        # Save primary model
        m.save_model(str(model_dir / "model.json"))

        # Save ensemble seeds
        for seed in [42, 43, 44, 45, 46]:
            m.save_model(str(model_dir / f"model_seed_{seed}.json"))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        assert len(model._ensemble_models) == 5

    def test_single_model_fallback(self, tmp_path: Path) -> None:
        """Without ensemble files, falls back to single model prediction."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model_dir = tmp_path / "crypto_model"
        model_dir.mkdir()
        (model_dir / "features.json").write_text(json.dumps(["f1", "f2"]))

        import xgboost as xgb

        m = xgb.XGBClassifier(n_estimators=2, max_depth=2, random_state=42)
        X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0], [7.0, 8.0]])
        y = np.array([0, 1, 0, 1])
        m.fit(X, y)
        m.save_model(str(model_dir / "model.json"))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()

        assert len(model._ensemble_models) == 0

    def test_ensemble_prediction_averages(self, tmp_path: Path) -> None:
        """Ensemble prediction returns mean of all seed probabilities."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model_dir = tmp_path / "crypto_model"
        model_dir.mkdir()

        import xgboost as xgb

        # Train 5 models with different seeds
        X = np.random.RandomState(42).randn(100, 3)
        y = (X[:, 0] > 0).astype(int)

        features = ["f1", "f2", "f3"]
        (model_dir / "features.json").write_text(json.dumps(features))

        for seed in [42, 43, 44, 45, 46]:
            m = xgb.XGBClassifier(n_estimators=10, max_depth=3, random_state=seed)
            m.fit(X, y)
            m.save_model(str(model_dir / f"model_seed_{seed}.json"))

        # Also save primary
        m0 = xgb.XGBClassifier(n_estimators=10, max_depth=3, random_state=42)
        m0.fit(X, y)
        m0.save_model(str(model_dir / "model.json"))

        model = CryptoPredictionModel(model_dir=str(model_dir))
        model.load()
        assert len(model._ensemble_models) == 5

        # Mock feature extraction to return known features
        meta = self._make_metadata()
        mock_extractor = MagicMock()
        mock_extractor.extract.return_value = {"f1": 0.5, "f2": -0.3, "f3": 1.0}
        model._extractor = mock_extractor

        import pandas as pd

        prices = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=100, freq="D"),
                "open": np.random.RandomState(1).uniform(90000, 100000, 100),
                "high": np.random.RandomState(2).uniform(90000, 100000, 100),
                "low": np.random.RandomState(3).uniform(90000, 100000, 100),
                "close": np.random.RandomState(4).uniform(90000, 100000, 100),
                "volume": np.random.RandomState(5).uniform(1e9, 5e9, 100),
            }
        )

        result = model.predict_full("KXBTC-260215-T95000", meta, prices=prices)
        assert "probability" in result
        assert 0.0 < result["probability"] < 1.0
        assert "ensemble_std" in result
        assert result["ensemble_std"] >= 0

    def test_ensemble_std_computed(self, tmp_path: Path) -> None:
        """Ensemble std captures disagreement between models."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        model._loaded = True
        model._feature_names = ["f1"]

        # Create mock ensemble with disagreeing predictions
        mock_models = []
        for prob in [0.3, 0.5, 0.7, 0.4, 0.6]:
            m = MagicMock()
            m.predict_proba.return_value = np.array([[1.0 - prob, prob]])
            mock_models.append(m)

        model._ensemble_models = mock_models
        model._xgb_model = mock_models[0]
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {"f1": 0.5}

        import pandas as pd

        prices = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=100, freq="D"),
                "open": [100] * 100,
                "high": [100] * 100,
                "low": [100] * 100,
                "close": [100] * 100,
                "volume": [1e9] * 100,
            }
        )

        meta = self._make_metadata()
        result = model._predict_ml(meta, prices=prices)

        assert result is not None
        expected_std = float(np.std([0.3, 0.5, 0.7, 0.4, 0.6]))
        assert abs(result["ensemble_std"] - expected_std) < 0.01

    def test_ensemble_uncertainty_in_output(self, tmp_path: Path) -> None:
        """ensemble_uncertainty field is present when ensemble is loaded."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        model._loaded = True
        model._feature_names = ["f1"]

        mock_m = MagicMock()
        mock_m.predict_proba.return_value = np.array([[0.4, 0.6]])
        model._ensemble_models = [mock_m, mock_m]  # 2 identical = 0 std
        model._xgb_model = mock_m
        model._extractor = MagicMock()
        model._extractor.extract.return_value = {"f1": 0.5}

        import pandas as pd

        prices = pd.DataFrame(
            {
                "timestamp": pd.date_range("2025-01-01", periods=100, freq="D"),
                "open": [100] * 100,
                "high": [100] * 100,
                "low": [100] * 100,
                "close": [100] * 100,
                "volume": [1e9] * 100,
            }
        )

        meta = self._make_metadata()
        result = model._predict_ml(meta, prices=prices)
        assert result is not None
        assert "ensemble_uncertainty" in result
        assert result["ensemble_uncertainty"] == 0.0  # identical models

    def test_backward_compat_no_ensemble(self) -> None:
        """Model works fine without any ensemble files."""
        from sibyl.domains.crypto.model import CryptoPredictionModel

        model = CryptoPredictionModel()
        model._loaded = True
        assert len(model._ensemble_models) == 0


# -- NFL ensemble tests -------------------------------------------------------


class TestNFLEnsemble:
    """NFL model ensemble prediction tests."""

    def test_nfl_ensemble_loads(self, tmp_path: Path) -> None:
        """NFL model loads ensemble win_prob models."""
        from sibyl.domains.nfl.model import NFLPredictionModel

        model_dir = tmp_path / "nfl_model"
        model_dir.mkdir()

        import xgboost as xgb

        X = np.random.RandomState(42).randn(50, 5)

        # Create and save all 3 primary models
        y_class = (X[:, 0] > 0).astype(int)
        y_reg = X[:, 0] * 3.0

        model_specs = [
            ("spread_model", False),
            ("total_model", False),
            ("win_prob_model", True),
        ]
        for name, is_cls in model_specs:
            if is_cls:
                m = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=42)
                m.fit(X, y_class)
            else:
                m = xgb.XGBRegressor(n_estimators=5, max_depth=2, random_state=42)
                m.fit(X, y_reg)
            m.save_model(str(model_dir / f"{name}.json"))

        # Save feature names
        (model_dir / "feature_names.json").write_text(json.dumps(["f1", "f2", "f3", "f4", "f5"]))

        # Save ensemble win_prob models
        for seed in [42, 43, 44, 45, 46]:
            m = xgb.XGBClassifier(n_estimators=5, max_depth=2, random_state=seed)
            m.fit(X, y_class)
            m.save_model(str(model_dir / f"win_prob_seed_{seed}.json"))

        model = NFLPredictionModel(model_dir=str(model_dir))
        model.load()

        assert len(model._ensemble_win_prob) == 5

    def test_nfl_ensemble_prediction(self, tmp_path: Path) -> None:
        """NFL ensemble uses mean prediction across seeds."""
        from sibyl.domains.nfl.model import NFLPredictionModel

        model = NFLPredictionModel()
        model._loaded = True
        model._feature_names = ["f1"]
        model._spread_std = 13.5
        model._total_std = 13.1

        import numpy as np

        # Mock spread and total models
        mock_spread = MagicMock()
        mock_spread.predict.return_value = np.array([-3.0])
        model._spread_model = mock_spread

        mock_total = MagicMock()
        mock_total.predict.return_value = np.array([45.0])
        model._total_model = mock_total

        # Mock ensemble with varying win probs
        ensemble = []
        for prob in [0.55, 0.60, 0.58, 0.62, 0.57]:
            m = MagicMock()
            m.predict_proba.return_value = np.array([[1.0 - prob, prob]])
            ensemble.append(m)
        model._ensemble_win_prob = ensemble
        model._win_prob_model = ensemble[0]

        # Mock feature extraction
        model._feature_extractor = MagicMock()
        model._get_features = MagicMock(return_value={"f1": 1.0})

        meta = ContractMetadata(
            domain="nfl",
            contract_type="win",
            raw_id="KXNFL-TEST",
            extra={"home_team": "KC", "away_team": "SF"},
        )

        # `week=5` is explicit because the model now resolves (season, week) from
        # the schedule when a caller supplies neither, and this fixture has no
        # game_date and no database. That is the same convention every NFL model
        # test uses. The metadata here is also not one the parser can produce —
        # contract_type "win" always carries away_team="" — so the week is what
        # keeps this test about ensemble plumbing rather than about resolution.
        result = model.predict_full("KXNFL-TEST", meta, week=5)
        assert "probability" in result
        assert "ensemble_std" in result
        assert "ensemble_uncertainty" in result
        # Probability goes through contract_probability which may modify
        assert 0.0 < result["probability"] < 1.0

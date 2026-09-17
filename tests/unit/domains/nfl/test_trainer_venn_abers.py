"""Tests for Venn-ABERS integration in NFLModelTrainer."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.nfl.trainer import NFLModelTrainer
from sibyl.learning.venn_abers import VennAbersCalibrator

from ..native_training_fixture import fixture_feature_batch


@pytest.fixture
def mock_db():
    """Mock NFLDatabase."""
    return MagicMock()


@pytest.fixture
def trainer(mock_db, tmp_path):
    """Create trainer with mock DB and temp output dir."""
    return NFLModelTrainer(db=mock_db, output_dir=tmp_path)


class TestFitVennAbers:
    """Tests for _fit_venn_abers method."""

    def test_returns_calibrator(self, trainer):
        """_fit_venn_abers returns a VennAbersCalibrator."""
        rng = np.random.default_rng(42)
        proba = rng.random(100)
        labels = (proba > 0.5).astype(int)

        cal = trainer._fit_venn_abers(proba, labels)
        assert isinstance(cal, VennAbersCalibrator)

    def test_with_numpy_arrays(self, trainer):
        """Works with raw numpy arrays (not just lists)."""
        proba = np.array([0.1, 0.3, 0.5, 0.7, 0.9])
        labels = np.array([0, 0, 1, 1, 1])

        cal = trainer._fit_venn_abers(proba, labels)
        assert isinstance(cal, VennAbersCalibrator)
        lo, hi = cal.predict_interval(0.5)
        assert lo <= hi

    def test_interval_ordering(self, trainer):
        """All intervals satisfy p_lower <= p_upper."""
        rng = np.random.default_rng(123)
        proba = rng.random(200)
        labels = (proba > 0.5).astype(int)

        cal = trainer._fit_venn_abers(proba, labels)
        assert cal is not None

        for score in np.linspace(0.05, 0.95, 20):
            lo, hi = cal.predict_interval(score)
            assert lo <= hi

    def test_returns_none_on_failure(self, trainer):
        """Returns None gracefully if fitting fails."""
        cal = trainer._fit_venn_abers(np.array([]), np.array([]))
        assert cal is None


class TestVennAbersSavedInTrainFlow:
    """Tests that train() saves venn_abers.json."""

    def test_venn_abers_saved_to_output_dir(self, trainer, mock_db, tmp_path):
        """Mock the full train flow and verify venn_abers.json is written."""
        import sklearn.metrics  # noqa: F401 — pre-import before xgboost mock

        # Build minimal synthetic data
        n_train, n_val, n_feat = 40, 10, 5
        game_ids = list(range(100, 100 + n_train + n_val))
        seasons = [2023] * n_train + [2024] * n_val

        games_df = pd.DataFrame(
            {
                "game_id": game_ids,
                "season": seasons,
                "week": list(range(1, n_train + 1)) + list(range(1, n_val + 1)),
                "home_team": ["KC"] * (n_train + n_val),
                "away_team": ["DEN"] * (n_train + n_val),
                "home_score": np.random.randint(14, 35, n_train + n_val),
                "away_score": np.random.randint(10, 30, n_train + n_val),
            }
        )
        mock_db.fetch_dataframe.return_value = games_df

        features_df = pd.DataFrame(
            np.random.randn(n_train + n_val, n_feat),
            index=game_ids,
            columns=[f"feat_{i}" for i in range(n_feat)],
        )

        # Mock feature extraction to return synthetic features
        with patch.object(
            NFLModelTrainer,
            "_extract_features_batch",
            side_effect=fixture_feature_batch(trainer, "nfl", features_df),
        ):
            # Mock XGBoost
            mock_xgb_module = MagicMock()

            # Create mock models — predict_proba/predict must match input size
            # since the 3-way val split means calibration uses a subset of val
            mock_classifier = MagicMock()
            mock_classifier.predict_proba.side_effect = lambda X: np.column_stack(
                [np.random.rand(len(X)), np.random.rand(len(X))]
            )
            mock_classifier.feature_importances_ = np.ones(n_feat) / n_feat

            mock_regressor = MagicMock()
            mock_regressor.predict.side_effect = lambda X: np.random.randn(len(X))
            mock_regressor.feature_importances_ = np.ones(n_feat) / n_feat
            # The artifact contract hashes the files actually saved by heads.
            for head in (mock_classifier, mock_regressor):
                head.save_model.side_effect = lambda path: Path(path).write_text("{}")

            mock_xgb_module.XGBClassifier.return_value = mock_classifier
            mock_xgb_module.XGBRegressor.return_value = mock_regressor

            with patch.dict("sys.modules", {"xgboost": mock_xgb_module}):
                trainer.train(
                    seasons=[2023, 2024],
                    val_season=2024,
                )

        venn_path = tmp_path / "venn_abers.json"
        assert venn_path.exists()

        data = json.loads(venn_path.read_text())
        assert "scores" in data
        assert "labels" in data

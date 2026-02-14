"""Tests for NFLModelTrainer (data pipeline + training)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.nfl.trainer import NFLModelTrainer


@pytest.fixture
def mock_db():
    """Mock NFLDatabase."""
    return MagicMock()


@pytest.fixture
def trainer(mock_db, tmp_path):
    """Create trainer with mock DB and temp output dir."""
    return NFLModelTrainer(db=mock_db, output_dir=tmp_path)


class TestQueryCompletedGames:
    """Test _query_completed_games."""

    def test_returns_dataframe(self, trainer, mock_db):
        mock_db.fetch_dataframe.return_value = pd.DataFrame({
            "game_id": ["g1", "g2"],
            "season": [2024, 2024],
            "week": [1, 2],
            "home_team": ["KC", "BUF"],
            "away_team": ["DEN", "MIA"],
            "home_score": [27, 31],
            "away_score": [20, 24],
        })
        result = trainer._query_completed_games([2024])
        assert len(result) == 2
        mock_db.fetch_dataframe.assert_called_once()

    def test_empty_when_no_data(self, trainer, mock_db):
        mock_db.fetch_dataframe.return_value = pd.DataFrame()
        result = trainer._query_completed_games([2024])
        assert result.empty


class TestCreateTargets:
    """Test target computation from scores."""

    def test_target_columns(self, trainer):
        games_df = pd.DataFrame({
            "game_id": ["g1", "g2"],
            "home_score": [27, 20],
            "away_score": [20, 24],
        })
        targets = trainer._create_targets(games_df)
        assert list(targets.columns) == ["home_win", "spread", "total"]

    def test_home_win_binary(self, trainer):
        games_df = pd.DataFrame({
            "game_id": ["g1", "g2", "g3"],
            "home_score": [27, 20, 24],
            "away_score": [20, 24, 24],
        })
        targets = trainer._create_targets(games_df)
        assert targets["home_win"].tolist() == [1, 0, 0]  # Tie counts as loss

    def test_spread_calculation(self, trainer):
        games_df = pd.DataFrame({
            "game_id": ["g1"],
            "home_score": [30],
            "away_score": [17],
        })
        targets = trainer._create_targets(games_df)
        assert targets["spread"].iloc[0] == 13.0  # KC won by 13

    def test_total_calculation(self, trainer):
        games_df = pd.DataFrame({
            "game_id": ["g1"],
            "home_score": [30],
            "away_score": [17],
        })
        targets = trainer._create_targets(games_df)
        assert targets["total"].iloc[0] == 47.0


class TestTemporalSplit:
    """Test temporal train/test splitting."""

    def test_split_by_season(self, trainer):
        games_df = pd.DataFrame({
            "game_id": ["g1", "g2", "g3", "g4"],
            "season": [2023, 2023, 2024, 2024],
        })
        features_df = pd.DataFrame(
            {"f1": [1, 2, 3, 4], "f2": [5, 6, 7, 8]},
            index=["g1", "g2", "g3", "g4"],
        )
        features_df.index.name = "game_id"
        targets_df = pd.DataFrame(
            {"home_win": [1, 0, 1, 0], "spread": [7, -3, 10, -1], "total": [44, 38, 51, 40]},
            index=["g1", "g2", "g3", "g4"],
        )
        targets_df.index.name = "game_id"

        X_train, X_val, y_train, y_val = trainer._temporal_split(
            features_df, targets_df, games_df, val_season=2024
        )

        assert len(X_train) == 2
        assert len(X_val) == 2
        assert list(X_train.index) == ["g1", "g2"]
        assert list(X_val.index) == ["g3", "g4"]

    def test_empty_val_when_all_train(self, trainer):
        games_df = pd.DataFrame({
            "game_id": ["g1", "g2"],
            "season": [2023, 2023],
        })
        features_df = pd.DataFrame({"f1": [1, 2]}, index=["g1", "g2"])
        features_df.index.name = "game_id"
        targets_df = pd.DataFrame(
            {"home_win": [1, 0], "spread": [7, -3], "total": [44, 38]},
            index=["g1", "g2"],
        )
        targets_df.index.name = "game_id"

        X_train, X_val, _, _ = trainer._temporal_split(
            features_df, targets_df, games_df, val_season=2025
        )
        assert len(X_train) == 2
        assert len(X_val) == 0


class TestTrainPipeline:
    """Test the full train() method with synthetic data."""

    def test_train_produces_5_artifacts(self, mock_db, tmp_path):
        """Train with synthetic data, verify 5 files saved."""
        # Create synthetic games
        n_games = 20
        games_df = pd.DataFrame({
            "game_id": [f"g{i}" for i in range(n_games)],
            "season": [2023] * 15 + [2024] * 5,
            "week": list(range(1, 16)) + list(range(1, 6)),
            "home_team": ["KC"] * n_games,
            "away_team": ["DEN"] * n_games,
            "home_score": np.random.randint(14, 35, n_games),
            "away_score": np.random.randint(14, 35, n_games),
        })
        mock_db.fetch_dataframe.return_value = games_df

        # Create synthetic features (5 features per game)
        n_features = 5
        rng = np.random.RandomState(42)
        features_data = {
            f"feat_{i}": rng.randn(n_games) for i in range(n_features)
        }
        features_data["game_id"] = games_df["game_id"].tolist()

        # Mock the feature extractor
        feature_idx = [0]

        def mock_extract(home, away, season, week):
            idx = feature_idx[0]
            feature_idx[0] += 1
            return {f"feat_{i}": features_data[f"feat_{i}"][idx] for i in range(n_features)}

        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch(
            "sibyl.domains.nfl.trainer.NFLFeatureExtractor"
        ) as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2023, 2024], val_season=2024
            )

        # Check 5 artifact files
        assert (tmp_path / "spread_model.json").exists()
        assert (tmp_path / "total_model.json").exists()
        assert (tmp_path / "win_prob_model.json").exists()
        assert (tmp_path / "feature_names.json").exists()
        assert (tmp_path / "metadata.json").exists()

        # Check feature_names.json content
        with open(tmp_path / "feature_names.json") as f:
            names = json.load(f)
        assert len(names) == n_features

        # Check metadata structure
        with open(tmp_path / "metadata.json") as f:
            meta = json.load(f)
        assert "metrics" in meta
        assert "train_seasons" in meta
        assert meta["n_features"] == n_features
        assert meta["val_season"] == 2024

    def test_train_returns_metrics(self, mock_db, tmp_path):
        """Train returns metrics dict with expected keys."""
        n_games = 20
        games_df = pd.DataFrame({
            "game_id": [f"g{i}" for i in range(n_games)],
            "season": [2023] * 15 + [2024] * 5,
            "week": list(range(1, 16)) + list(range(1, 6)),
            "home_team": ["KC"] * n_games,
            "away_team": ["DEN"] * n_games,
            "home_score": np.random.randint(14, 35, n_games),
            "away_score": np.random.randint(14, 35, n_games),
        })
        mock_db.fetch_dataframe.return_value = games_df

        rng = np.random.RandomState(42)

        call_count = [0]

        def mock_extract(home, away, season, week):
            call_count[0] += 1
            return {f"feat_{i}": rng.randn() for i in range(5)}

        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch(
            "sibyl.domains.nfl.trainer.NFLFeatureExtractor"
        ) as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2023, 2024], val_season=2024
            )

        assert "spread_mae" in metrics
        assert "spread_rmse" in metrics
        assert "total_mae" in metrics
        assert "total_rmse" in metrics
        assert "win_accuracy" in metrics
        assert "win_auc" in metrics
        assert "win_brier" in metrics

    def test_train_raises_on_no_games(self, mock_db, tmp_path):
        """Raises ValueError when no games found."""
        mock_db.fetch_dataframe.return_value = pd.DataFrame()
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with pytest.raises(ValueError, match="No games found"):
            trainer.train(seasons=[2030], val_season=2031)

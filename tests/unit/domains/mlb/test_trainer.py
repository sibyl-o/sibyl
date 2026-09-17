"""Tests for MLBModelTrainer.

Tests cover query methods, target creation, temporal splitting,
sample weights, feature pruning, tuning, and end-to-end training
with mocked XGBoost and a synthetic MLBDatabase.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from ..native_training_fixture import fixture_feature_batch, mock_native_extractor

# ---------------------------------------------------------------------------
# Synthetic data helpers
# ---------------------------------------------------------------------------


def _make_games_df(n_per_season: int = 10, seasons: list[int] | None = None) -> pd.DataFrame:
    """Create a small synthetic mlb_games DataFrame.

    Returns a DataFrame with 2 seasons (2023, 2024) and n_per_season games each.
    """
    if seasons is None:
        seasons = [2023, 2024]
    rows = []
    gid = 1000
    for season in seasons:
        for i in range(n_per_season):
            home_score = 3 + (i % 5)
            away_score = 2 + ((i + 1) % 4)
            rows.append(
                {
                    "game_id": gid,
                    "season": season,
                    "game_date": f"{season}-06-{15 + i % 15:02d}",
                    "home_team": "NYY",
                    "away_team": "BOS",
                    "home_score": home_score,
                    "away_score": away_score,
                    "home_starter_id": 100 + i,
                    "away_starter_id": 200 + i,
                    "day_night": "D" if i % 2 == 0 else "N",
                    "doubleheader": "N",
                    "game_number": 1,
                    "series_game_number": (i % 3) + 1,
                    "series_length": 3,
                }
            )
            gid += 1
    return pd.DataFrame(rows)


def _make_features_df(games_df: pd.DataFrame, n_features: int = 10) -> pd.DataFrame:
    """Create synthetic features aligned with games_df."""
    np.random.seed(42)
    game_ids = games_df["game_id"].values
    data = np.random.randn(len(game_ids), n_features)
    cols = [f"feat_{i}" for i in range(n_features)]
    return pd.DataFrame(data, index=game_ids, columns=cols)


def _make_supporting_data() -> dict[str, pd.DataFrame]:
    """Return empty supporting DataFrames for feature extraction."""
    return {
        "pitching_df": pd.DataFrame(),
        "batting_df": pd.DataFrame(),
        "rosters_df": pd.DataFrame(),
        "standings_df": pd.DataFrame(),
        "statcast_df": pd.DataFrame(),
    }


class MockDB:
    """Stub MLBDatabase that returns synthetic DataFrames."""

    def __init__(self, games_df: pd.DataFrame | None = None) -> None:
        self._games = games_df if games_df is not None else _make_games_df()
        self._call_count = 0

    def fetch_dataframe(self, query: str, params=None) -> pd.DataFrame:
        self._call_count += 1
        q = query.strip().lower()
        if "mlb_games" in q:
            return self._games.copy()
        # Supporting data returns empty frames
        return pd.DataFrame()

    def close(self) -> None:
        pass


# ---------------------------------------------------------------------------
# Fake XGBoost models
# ---------------------------------------------------------------------------


class FakeXGBModel:
    """Minimal XGBoost model stand-in for unit tests."""

    def __init__(self, **kwargs):
        self._params = kwargs
        self.feature_importances_ = None
        self._fitted = False

    def fit(self, X, y, eval_set=None, sample_weight=None, verbose=False):
        self._fitted = True
        n_features = X.shape[1]
        # Produce deterministic importance scores
        raw = np.arange(1, n_features + 1, dtype=float)
        self.feature_importances_ = raw / raw.sum()
        return self

    def set_params(self, **kwargs):
        self._params.update(kwargs)
        return self

    def predict(self, X):
        return np.zeros(len(X))

    def predict_proba(self, X):
        # 50/50 probabilities
        n = len(X)
        return np.column_stack([np.full(n, 0.45), np.full(n, 0.55)])

    def save_model(self, path):
        Path(path).write_text("{}")


class FakeXGBModule:
    """Replaces the ``xgboost`` module inside ``train()``."""

    class XGBRegressor(FakeXGBModel):
        pass

    class XGBClassifier(FakeXGBModel):
        pass


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestQueryCompletedGames:
    def test_returns_dataframe(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        db = MockDB()
        trainer = MLBModelTrainer(db=db)
        result = trainer._query_completed_games([2023, 2024])
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 20  # 10 per season

    def test_empty_when_no_games(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        db = MockDB(games_df=pd.DataFrame())
        trainer = MLBModelTrainer(db=db)
        result = trainer._query_completed_games([2099])
        assert result.empty


class TestQuerySupportingData:
    def test_returns_all_keys(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        db = MockDB()
        trainer = MLBModelTrainer(db=db)
        supporting = trainer._query_supporting_data([2023])
        assert "rosters_df" in supporting
        assert "standings_df" in supporting
        # ADR-025: season-cumulative frames are no longer queried at all.
        assert "pitching_df" not in supporting
        assert "batting_df" not in supporting
        assert "statcast_df" not in supporting

    def test_handles_query_failure(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        db = MagicMock()
        db.fetch_dataframe.side_effect = Exception("connection error")
        trainer = MLBModelTrainer(db=db)
        supporting = trainer._query_supporting_data([2023])
        # All keys present with empty DataFrames
        assert all(isinstance(v, pd.DataFrame) for v in supporting.values())


class TestCreateTargets:
    def test_correct_targets(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games = pd.DataFrame(
            {
                "game_id": [1, 2, 3],
                "home_score": [5, 2, 7],
                "away_score": [3, 4, 7],
            }
        )
        trainer = MLBModelTrainer(db=MagicMock())
        targets = trainer._create_targets(games)

        assert list(targets["home_win"]) == [1, 0, 0]
        assert list(targets["spread"]) == [2.0, -2.0, 0.0]
        assert list(targets["total"]) == [8.0, 6.0, 14.0]


class TestTemporalSplit:
    def test_splits_by_season(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df()
        features = _make_features_df(games_df)
        targets = pd.DataFrame(
            {"home_win": np.ones(20), "spread": np.zeros(20), "total": np.full(20, 8.0)},
            index=games_df["game_id"],
        )

        trainer = MLBModelTrainer(db=MagicMock())
        X_train, X_val, y_train, y_val = trainer._temporal_split(
            features,
            targets,
            games_df,
            val_season=2024,
        )

        assert len(X_train) == 10  # 2023 only
        assert len(X_val) == 10  # 2024 only

    def test_raises_on_empty_val(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(seasons=[2022])
        features = _make_features_df(games_df)
        targets = pd.DataFrame(
            {"home_win": np.ones(10), "spread": np.zeros(10), "total": np.full(10, 8.0)},
            index=games_df["game_id"],
        )

        trainer = MLBModelTrainer(db=MagicMock())
        with pytest.raises(ValueError, match="Validation set is empty"):
            trainer._temporal_split(features, targets, games_df, val_season=2025)

    def test_raises_on_empty_train(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(seasons=[2025])
        features = _make_features_df(games_df)
        targets = pd.DataFrame(
            {"home_win": np.ones(10), "spread": np.zeros(10), "total": np.full(10, 8.0)},
            index=games_df["game_id"],
        )

        trainer = MLBModelTrainer(db=MagicMock())
        with pytest.raises(ValueError, match="Training set is empty"):
            trainer._temporal_split(features, targets, games_df, val_season=2025)


class TestComputeSampleWeights:
    def test_decay_shape(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df()
        features = _make_features_df(games_df)
        # Only train portion (season 2023)
        train_ids = games_df[games_df["season"] == 2023]["game_id"]
        X_train = features.loc[train_ids]

        trainer = MLBModelTrainer(db=MagicMock())
        weights = trainer._compute_sample_weights(games_df, X_train, val_season=2024)

        assert len(weights) == len(X_train)
        assert all(w > 0 for w in weights)
        # All same season -> all same weight
        assert np.allclose(weights, weights[0])

    def test_recent_seasons_weighted_higher(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(seasons=[2021, 2022, 2023])
        features = _make_features_df(games_df)
        # Train on all 3 seasons
        X_train = features

        trainer = MLBModelTrainer(db=MagicMock())
        weights = trainer._compute_sample_weights(games_df, X_train, val_season=2024)

        # 2023 games should have higher weight than 2021 games
        ids_2021 = games_df[games_df["season"] == 2021]["game_id"]
        ids_2023 = games_df[games_df["season"] == 2023]["game_id"]
        w2021 = weights[X_train.index.isin(ids_2021)]
        w2023 = weights[X_train.index.isin(ids_2023)]
        assert w2023[0] > w2021[0]


class TestTrainEndToEnd:
    """End-to-end training with mocked XGBoost and feature extractor."""

    @pytest.fixture()
    def trainer_and_dir(self, tmp_path):
        """Create a trainer with a mocked DB and tmp output dir."""
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        db = MockDB()
        output = tmp_path / "mlb_model"
        return MLBModelTrainer(db=db, output_dir=str(output)), output

    def test_train_produces_artifacts(self, trainer_and_dir):
        trainer, output_dir = trainer_and_dir

        # Patch xgboost import inside train()
        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.mlb.trainer.MLBModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "mlb", features)

            def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
                metrics["spread_mae"] = 1.5
                metrics["spread_rmse"] = 2.0
                metrics["total_mae"] = 2.5
                metrics["total_rmse"] = 3.0
                metrics["win_accuracy"] = 0.55
                metrics["win_auc"] = 0.60
                metrics["win_brier"] = 0.25

            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(seasons=[2023, 2024], val_season=2024)

        # Check metrics returned
        assert metrics["raw_primary_win_accuracy"] == 0.55
        assert 0.0 <= metrics["win_accuracy"] <= 1.0
        assert metrics["n_features"] == 10
        assert metrics["n_pruned"] == 0
        assert "n_val_es" in metrics
        assert "n_val_cal" in metrics
        assert metrics["n_val_es"] > 0
        assert metrics["n_val_cal"] > 0

        # Check artifacts saved
        assert (output_dir / "win_prob_model.json").exists()
        assert (output_dir / "spread_model.json").exists()
        assert (output_dir / "total_model.json").exists()
        assert (output_dir / "feature_names.json").exists()
        assert (output_dir / "feature_importance.json").exists()
        assert (output_dir / "metadata.json").exists()

        # Validate metadata
        meta = json.loads((output_dir / "metadata.json").read_text())
        assert meta["train_seasons"] == [2023, 2024]
        assert meta["val_season"] == 2024
        assert "training_time_seconds" in meta

    def test_train_with_pruning(self, trainer_and_dir):
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.mlb.trainer.MLBModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df, n_features=20)
            mock_extract.side_effect = fixture_feature_batch(trainer, "mlb", features)

            def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
                metrics["spread_mae"] = 1.5
                metrics["spread_rmse"] = 2.0
                metrics["total_mae"] = 2.5
                metrics["total_rmse"] = 3.0
                metrics["win_accuracy"] = 0.55
                metrics["win_auc"] = 0.60
                metrics["win_brier"] = 0.25

            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(
                seasons=[2023, 2024],
                val_season=2024,
                min_feature_importance=0.06,
            )

        # With 20 features and linear importance, pruning should remove some
        assert metrics["n_features_original"] == 20
        assert metrics["n_pruned"] > 0
        assert metrics["n_features"] < 20

        # Feature names file should only have pruned set
        saved_names = json.loads((output_dir / "feature_names.json").read_text())
        assert len(saved_names) == metrics["n_features"]

    def test_train_with_tuning(self, trainer_and_dir):
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.mlb.trainer.MLBModelTrainer._evaluate_models") as mock_eval,
            patch.object(trainer, "_tune_hyperparams") as mock_tune,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "mlb", features)
            mock_tune.return_value = {"max_depth": 5}

            def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
                metrics["spread_mae"] = 1.5
                metrics["spread_rmse"] = 2.0
                metrics["total_mae"] = 2.5
                metrics["total_rmse"] = 3.0
                metrics["win_accuracy"] = 0.55
                metrics["win_auc"] = 0.60
                metrics["win_brier"] = 0.25

            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(
                seasons=[2023, 2024],
                val_season=2024,
                tune=True,
            )

        mock_tune.assert_called_once()
        assert metrics["tuned_params"] == {"max_depth": 5}

    def test_train_raises_on_empty_games(self, trainer_and_dir):
        trainer, _ = trainer_and_dir

        with patch.object(trainer, "_query_completed_games", return_value=pd.DataFrame()):
            with pytest.raises(ValueError, match="No games found"):
                trainer.train(seasons=[2099], val_season=2099)

    def test_train_raises_on_empty_features(self, trainer_and_dir):
        trainer, _ = trainer_and_dir

        with patch.object(trainer, "_extract_features_batch", return_value=pd.DataFrame()):
            with pytest.raises(ValueError, match="Feature extraction returned no data"):
                trainer.train(seasons=[2023, 2024], val_season=2024)

    def test_train_with_mlflow_tracker(self, trainer_and_dir):
        trainer, output_dir = trainer_and_dir
        tracker = MagicMock()

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.mlb.trainer.MLBModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "mlb", features)

            def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
                metrics["spread_mae"] = 1.5
                metrics["spread_rmse"] = 2.0
                metrics["total_mae"] = 2.5
                metrics["total_rmse"] = 3.0
                metrics["win_accuracy"] = 0.55
                metrics["win_auc"] = 0.60
                metrics["win_brier"] = 0.25

            mock_eval.side_effect = _fake_eval

            trainer.train(
                seasons=[2023, 2024],
                val_season=2024,
                tracker=tracker,
            )

        tracker.log_params.assert_called_once()
        tracker.log_metrics.assert_called_once()
        tracker.log_feature_importance.assert_called_once()
        tracker.log_artifacts_dir.assert_called_once()

    def test_train_progress_callback(self, trainer_and_dir):
        trainer, _ = trainer_and_dir
        cb_calls = []

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.mlb.trainer.MLBModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "mlb", features)

            def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
                metrics["spread_mae"] = 1.0
                metrics["spread_rmse"] = 1.5
                metrics["total_mae"] = 1.0
                metrics["total_rmse"] = 1.5
                metrics["win_accuracy"] = 0.5
                metrics["win_auc"] = 0.5
                metrics["win_brier"] = 0.25

            mock_eval.side_effect = _fake_eval

            def progress_cb(current, total):
                cb_calls.append((current, total))

            trainer.train(
                seasons=[2023, 2024],
                val_season=2024,
                progress_cb=progress_cb,
            )

        # progress_cb is passed to _extract_features_batch, which we mocked,
        # so it won't actually be called. Just verify no crash.
        assert True

    def test_three_way_split_sizes(self, tmp_path):
        """Verify val is split into ~60% ES and ~40% calibration."""
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(n_per_season=20)
        db = MockDB(games_df)
        output_dir = tmp_path / "mlb_split"
        trainer = MLBModelTrainer(db=db, output_dir=str(output_dir))

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.mlb.trainer.MLBModelTrainer._evaluate_models") as mock_eval,
        ):
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "mlb", features)

            def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
                metrics["spread_mae"] = 1.5
                metrics["spread_rmse"] = 2.0
                metrics["total_mae"] = 2.5
                metrics["total_rmse"] = 3.0
                metrics["win_accuracy"] = 0.55
                metrics["win_auc"] = 0.60
                metrics["win_brier"] = 0.25

            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(seasons=[2023, 2024], val_season=2024)

        n_val = 20  # 20 games in val season
        n_val_es = metrics["n_val_es"]
        n_val_cal = metrics["n_val_cal"]

        # 60/40 split
        expected_es = int(n_val * 0.6)
        assert n_val_es == expected_es
        assert n_val_cal == (n_val - expected_es) // 2
        assert n_val_es + n_val_cal + metrics["n_val_eval"] == n_val


class TestExtractFeaturesBatch:
    """Test parallel feature extraction integration."""

    def test_returns_dataframe_with_features(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(n_per_season=3, seasons=[2024])
        db = MockDB(games_df)
        trainer = MLBModelTrainer(db=db)
        supporting = _make_supporting_data()

        # Patch the extractor to return simple features
        def _fake_extract(game, **kwargs):
            return {"feat_a": 1.0, "feat_b": 2.0}

        with mock_native_extractor("mlb") as MockExtractor:
            instance = MockExtractor.return_value
            instance.extract.side_effect = _fake_extract

            result = trainer._extract_features_batch(games_df, supporting)

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 3
        assert "feat_a" in result.columns
        assert "feat_b" in result.columns

    def test_skips_failed_games(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(n_per_season=3, seasons=[2024])
        db = MockDB(games_df)
        trainer = MLBModelTrainer(db=db)
        supporting = _make_supporting_data()

        call_count = [0]

        def _sometimes_fail(game, **kwargs):
            call_count[0] += 1
            if call_count[0] == 2:
                raise ValueError("boom")
            return {"feat_a": 1.0}

        with mock_native_extractor("mlb") as MockExtractor:
            instance = MockExtractor.return_value
            instance.extract.side_effect = _sometimes_fail

            result = trainer._extract_features_batch(games_df, supporting)

        # One game failed, so 2 out of 3 should succeed
        assert len(result) == 2

    def test_emits_throttled_journal_heartbeat(self, caplog):
        """Extraction logs throttled progress to the journal (OPS #1790).

        The rich Progress bar (progress_cb) renders nothing under systemd's
        non-TTY journal, so without an explicit logger heartbeat a slow
        extraction looks like a hang and a TimeoutStartSec kill is
        undiagnosable from journalctl. Assert progress lines are emitted,
        throttled (not one-per-game), and end with an all-games line.
        """
        import logging

        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(n_per_season=25, seasons=[2024])  # 25 games
        db = MockDB(games_df)
        trainer = MLBModelTrainer(db=db)
        supporting = _make_supporting_data()

        with (
            mock_native_extractor("mlb") as MockExtractor,
            caplog.at_level(logging.INFO, logger="sibyl.domains.mlb.trainer"),
        ):
            MockExtractor.return_value.extract.side_effect = lambda game, **kw: {"feat_a": 1.0}
            result = trainer._extract_features_batch(games_df, supporting)

        assert len(result) == 25
        progress = [
            r.getMessage()
            for r in caplog.records
            if "Feature extraction progress" in r.getMessage()
        ]
        # Heartbeats emitted, but throttled to ~10 lines (not one per game).
        assert progress, "expected journal heartbeat lines during extraction"
        assert len(progress) < 25, progress
        # Final heartbeat reports every game processed.
        assert any("25/25 games" in m for m in progress), progress


class TestTuneHyperparams:
    """Test grid search tuning."""

    def test_returns_best_params(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        games_df = _make_games_df(seasons=[2022, 2023, 2024])
        features = _make_features_df(games_df, n_features=5)
        targets = pd.DataFrame(
            {
                "home_win": np.random.randint(0, 2, len(games_df)),
                "spread": np.random.randn(len(games_df)),
                "total": np.random.randn(len(games_df)) + 8,
            },
            index=games_df["game_id"],
        )

        trainer = MLBModelTrainer(db=MagicMock())
        sample_weights = np.ones(len(features))

        with patch.dict("sys.modules", {"xgboost": FakeXGBModule}):
            result = trainer._tune_hyperparams(
                features,
                targets,
                games_df,
                val_season=2024,
                sample_weights=sample_weights,
            )

        assert isinstance(result, dict)
        # Should contain keys from _PARAM_GRID
        assert "max_depth" in result or result == {}


class TestFitWithEarlyStopping:
    """Test early stopping fallback logic."""

    def test_normal_fit_succeeds(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        model = FakeXGBModel()
        X = pd.DataFrame({"a": [1, 2, 3]})
        y = pd.Series([0, 1, 0])

        MLBModelTrainer._fit_with_early_stopping(
            model,
            X,
            y,
            X,
            y,
            "test",
        )
        assert model._fitted

    def test_falls_back_on_failure(self):
        from sibyl.domains.mlb.trainer import MLBModelTrainer

        model = MagicMock()
        model.fit.side_effect = [Exception("eval_set error"), None]

        X = pd.DataFrame({"a": [1, 2, 3]})
        y = pd.Series([0, 1, 0])

        MLBModelTrainer._fit_with_early_stopping(
            model,
            X,
            y,
            X,
            y,
            "test",
        )
        # First call with eval_set failed, second call without
        assert model.fit.call_count == 2
        model.set_params.assert_called_once_with(early_stopping_rounds=None)

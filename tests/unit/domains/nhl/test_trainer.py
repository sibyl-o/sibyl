"""Tests for NHLModelTrainer.

Tests cover query methods, target creation, temporal splitting,
sample weights, feature extraction, tuning, and end-to-end training
with mocked XGBoost and a synthetic NHLDatabase.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
import sklearn.metrics  # noqa: F401 — pre-import to avoid scipy reload crash in patched tests

from sibyl.domains.nhl.trainer import NHLModelTrainer

from ..native_training_fixture import fixture_feature_batch, mock_native_extractor

# ---------------------------------------------------------------------------
# Synthetic data helpers
# ---------------------------------------------------------------------------


def _make_games_df(
    n_per_season: int = 10,
    seasons: list[int] | None = None,
) -> pd.DataFrame:
    """Create a small synthetic nhl_games DataFrame."""
    if seasons is None:
        seasons = [2024, 2025]
    rows = []
    gid = 2025020000
    for season in seasons:
        for i in range(n_per_season):
            home_score = 3 + (i % 4)
            away_score = 2 + ((i + 1) % 3)
            rows.append(
                {
                    "game_id": gid,
                    "season": season,
                    "game_date": f"{season - 1}-11-{10 + i % 20:02d}",
                    "home_team": "TOR",
                    "away_team": "MTL",
                    "home_score": home_score,
                    "away_score": away_score,
                    "home_starter_id": 8478048,
                    "away_starter_id": 8478050,
                    "home_shots": 30 + i,
                    "away_shots": 25 + i,
                    "game_type": "R",
                    "venue": "Scotiabank Arena",
                }
            )
            gid += 1
    return pd.DataFrame(rows)


def _make_features_df(
    games_df: pd.DataFrame,
    n_features: int = 10,
) -> pd.DataFrame:
    """Create synthetic features aligned with games_df."""
    np.random.seed(42)
    game_ids = games_df["game_id"].values
    data = np.random.randn(len(game_ids), n_features)
    cols = [f"feat_{i}" for i in range(n_features)]
    return pd.DataFrame(data, index=game_ids, columns=cols)


def _make_supporting_data() -> dict[str, pd.DataFrame]:
    """Return empty supporting DataFrames for feature extraction."""
    return {
        "goalie_df": pd.DataFrame(),
        "skater_df": pd.DataFrame(),
        "rosters_df": pd.DataFrame(),
        "standings_df": pd.DataFrame(),
    }


def _make_targets(games_df: pd.DataFrame) -> pd.DataFrame:
    """Build target DataFrame from games_df scores."""
    home = games_df["home_score"].astype(float)
    away = games_df["away_score"].astype(float)
    return pd.DataFrame(
        {
            "home_win": (home.values > away.values).astype(int),
            "spread": (home.values - away.values).astype(float),
            "total": (home.values + away.values).astype(float),
        },
        index=games_df["game_id"],
    )


# ---------------------------------------------------------------------------
# Mock DB
# ---------------------------------------------------------------------------


class MockDB:
    """Stub NHLDatabase that returns synthetic DataFrames."""

    def __init__(self, games_df: pd.DataFrame | None = None) -> None:
        self._games = games_df if games_df is not None else _make_games_df()
        self._call_count = 0

    def fetch_dataframe(self, query: str, params=None) -> pd.DataFrame:
        self._call_count += 1
        q = query.strip().lower()
        if "nhl_games" in q:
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
        raw = np.arange(1, n_features + 1, dtype=float)
        self.feature_importances_ = raw / raw.sum()
        return self

    def set_params(self, **kwargs):
        self._params.update(kwargs)
        return self

    def predict(self, X):
        return np.zeros(len(X))

    def predict_proba(self, X):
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
# Helper to patch eval and extract, used by multiple test classes
# ---------------------------------------------------------------------------


def _fake_eval(sm, tm, wm, X_val, y_val, metrics):
    metrics["spread_mae"] = 1.2
    metrics["spread_rmse"] = 1.8
    metrics["total_mae"] = 2.0
    metrics["total_rmse"] = 2.5
    metrics["win_accuracy"] = 0.58
    metrics["win_auc"] = 0.63
    metrics["win_brier"] = 0.23


# ---------------------------------------------------------------------------
# Tests: Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_stores_db_reference(self) -> None:
        db = MagicMock()
        trainer = NHLModelTrainer(db=db)
        assert trainer.db is db

    def test_stores_output_dir_as_path(self) -> None:
        db = MagicMock()
        trainer = NHLModelTrainer(db=db, output_dir="/tmp/nhl_test")
        assert isinstance(trainer.output_dir, Path)
        assert str(trainer.output_dir) == "/tmp/nhl_test"

    def test_default_output_dir(self) -> None:
        db = MagicMock()
        trainer = NHLModelTrainer(db=db)
        assert trainer.output_dir == Path("./models")

    def test_default_hyperparams_exist(self) -> None:
        assert "max_depth" in NHLModelTrainer.DEFAULT_HYPERPARAMS
        assert "learning_rate" in NHLModelTrainer.DEFAULT_HYPERPARAMS
        assert "n_estimators" in NHLModelTrainer.DEFAULT_HYPERPARAMS


# ---------------------------------------------------------------------------
# Tests: _query_completed_games
# ---------------------------------------------------------------------------


class TestQueryCompletedGames:
    def test_returns_dataframe(self) -> None:
        db = MockDB()
        trainer = NHLModelTrainer(db=db)
        result = trainer._query_completed_games([2024, 2025])
        assert isinstance(result, pd.DataFrame)
        assert len(result) == 20

    def test_empty_when_no_games(self) -> None:
        db = MockDB(games_df=pd.DataFrame())
        trainer = NHLModelTrainer(db=db)
        result = trainer._query_completed_games([2099])
        assert result.empty

    def test_calls_fetch_dataframe(self) -> None:
        db = MagicMock()
        db.fetch_dataframe.return_value = pd.DataFrame({"game_id": [1], "season": [2025]})
        trainer = NHLModelTrainer(db=db)
        trainer._query_completed_games([2025])
        db.fetch_dataframe.assert_called_once()

    def test_passes_seasons_to_query(self) -> None:
        db = MagicMock()
        db.fetch_dataframe.return_value = pd.DataFrame()
        trainer = NHLModelTrainer(db=db)
        trainer._query_completed_games([2024, 2025])
        _, params = db.fetch_dataframe.call_args.args
        assert params == ([2024, 2025],)


# ---------------------------------------------------------------------------
# Tests: _query_supporting_data
# ---------------------------------------------------------------------------


class TestQuerySupportingData:
    def test_returns_all_keys(self) -> None:
        db = MockDB()
        trainer = NHLModelTrainer(db=db)
        supporting = trainer._query_supporting_data([2025])
        # ADR-025: season-cumulative frames no longer queried at all.
        assert "goalie_df" not in supporting
        assert "skater_df" not in supporting
        assert "rosters_df" in supporting
        assert "standings_df" in supporting

    def test_all_values_are_dataframes(self) -> None:
        db = MockDB()
        trainer = NHLModelTrainer(db=db)
        supporting = trainer._query_supporting_data([2025])
        assert all(isinstance(v, pd.DataFrame) for v in supporting.values())

    def test_handles_query_failure(self) -> None:
        db = MagicMock()
        db.fetch_dataframe.side_effect = Exception("connection error")
        trainer = NHLModelTrainer(db=db)
        supporting = trainer._query_supporting_data([2025])
        assert all(isinstance(v, pd.DataFrame) for v in supporting.values())
        assert all(len(v) == 0 for v in supporting.values())

    def test_partial_failure_still_returns_other_keys(self) -> None:
        call_count = [0]

        def _side_effect(query, params=None):
            call_count[0] += 1
            if call_count[0] == 2:
                raise RuntimeError("timeout")
            return pd.DataFrame({"col": [1]})

        db = MagicMock()
        db.fetch_dataframe.side_effect = _side_effect
        trainer = NHLModelTrainer(db=db)
        supporting = trainer._query_supporting_data([2025])

        # 2 total keys (ADR-025 removed goalie/skater), 1 failed -> 1 non-empty
        non_empty = sum(1 for v in supporting.values() if len(v) > 0)
        assert non_empty == 1


# ---------------------------------------------------------------------------
# Tests: _create_targets
# ---------------------------------------------------------------------------


class TestCreateTargets:
    def test_correct_home_win(self) -> None:
        games = pd.DataFrame(
            {
                "game_id": [1, 2, 3],
                "home_score": [5, 2, 3],
                "away_score": [3, 4, 3],
            }
        )
        trainer = NHLModelTrainer(db=MagicMock())
        targets = trainer._create_targets(games)

        assert list(targets["home_win"]) == [1, 0, 0]

    def test_correct_spread(self) -> None:
        games = pd.DataFrame(
            {
                "game_id": [1, 2, 3],
                "home_score": [5, 2, 3],
                "away_score": [3, 4, 3],
            }
        )
        trainer = NHLModelTrainer(db=MagicMock())
        targets = trainer._create_targets(games)

        assert list(targets["spread"]) == [2.0, -2.0, 0.0]

    def test_correct_total(self) -> None:
        games = pd.DataFrame(
            {
                "game_id": [1, 2, 3],
                "home_score": [5, 2, 3],
                "away_score": [3, 4, 3],
            }
        )
        trainer = NHLModelTrainer(db=MagicMock())
        targets = trainer._create_targets(games)

        assert list(targets["total"]) == [8.0, 6.0, 6.0]

    def test_index_is_game_id(self) -> None:
        games = pd.DataFrame(
            {
                "game_id": [100, 200],
                "home_score": [4, 1],
                "away_score": [2, 3],
            }
        )
        trainer = NHLModelTrainer(db=MagicMock())
        targets = trainer._create_targets(games)

        assert list(targets.index) == [100, 200]

    def test_tie_is_not_home_win(self) -> None:
        """Tied regulation scores (e.g. before OT) should not be home_win=1."""
        games = pd.DataFrame(
            {
                "game_id": [1],
                "home_score": [3],
                "away_score": [3],
            }
        )
        trainer = NHLModelTrainer(db=MagicMock())
        targets = trainer._create_targets(games)
        assert targets["home_win"].iloc[0] == 0


# ---------------------------------------------------------------------------
# Tests: _temporal_split
# ---------------------------------------------------------------------------


class TestTemporalSplit:
    def test_splits_by_season(self) -> None:
        games_df = _make_games_df()
        features = _make_features_df(games_df)
        targets = _make_targets(games_df)

        trainer = NHLModelTrainer(db=MagicMock())
        X_train, X_val, y_train, y_val = trainer._temporal_split(
            features,
            targets,
            games_df,
            val_season=2025,
        )

        assert len(X_train) == 10  # season 2024 only
        assert len(X_val) == 10  # season 2025 only

    def test_train_before_val(self) -> None:
        """All train game seasons must be < val_season."""
        games_df = _make_games_df(seasons=[2023, 2024, 2025])
        features = _make_features_df(games_df)
        targets = _make_targets(games_df)

        trainer = NHLModelTrainer(db=MagicMock())
        X_train, X_val, y_train, y_val = trainer._temporal_split(
            features,
            targets,
            games_df,
            val_season=2025,
        )

        assert len(X_train) == 20  # 2023 + 2024
        assert len(X_val) == 10  # 2025

    def test_raises_on_empty_val(self) -> None:
        games_df = _make_games_df(seasons=[2023])
        features = _make_features_df(games_df)
        targets = _make_targets(games_df)

        trainer = NHLModelTrainer(db=MagicMock())
        with pytest.raises(ValueError, match="Validation set is empty"):
            trainer._temporal_split(features, targets, games_df, val_season=2026)

    def test_raises_on_empty_train(self) -> None:
        games_df = _make_games_df(seasons=[2026])
        features = _make_features_df(games_df)
        targets = _make_targets(games_df)

        trainer = NHLModelTrainer(db=MagicMock())
        with pytest.raises(ValueError, match="Training set is empty"):
            trainer._temporal_split(features, targets, games_df, val_season=2026)


# ---------------------------------------------------------------------------
# Tests: _compute_sample_weights
# ---------------------------------------------------------------------------


class TestComputeSampleWeights:
    def test_returns_array_of_correct_length(self) -> None:
        games_df = _make_games_df()
        features = _make_features_df(games_df)
        train_ids = games_df[games_df["season"] == 2024]["game_id"]
        X_train = features.loc[train_ids]

        trainer = NHLModelTrainer(db=MagicMock())
        weights = trainer._compute_sample_weights(games_df, X_train, val_season=2025)

        assert len(weights) == len(X_train)

    def test_all_positive_weights(self) -> None:
        games_df = _make_games_df()
        features = _make_features_df(games_df)
        train_ids = games_df[games_df["season"] == 2024]["game_id"]
        X_train = features.loc[train_ids]

        trainer = NHLModelTrainer(db=MagicMock())
        weights = trainer._compute_sample_weights(games_df, X_train, val_season=2025)

        assert all(w > 0 for w in weights)

    def test_same_season_same_weight(self) -> None:
        games_df = _make_games_df(seasons=[2024])
        features = _make_features_df(games_df)
        X_train = features

        trainer = NHLModelTrainer(db=MagicMock())
        weights = trainer._compute_sample_weights(games_df, X_train, val_season=2025)

        assert np.allclose(weights, weights[0])

    def test_recent_seasons_weighted_higher(self) -> None:
        games_df = _make_games_df(seasons=[2022, 2023, 2024])
        features = _make_features_df(games_df)
        X_train = features

        trainer = NHLModelTrainer(db=MagicMock())
        weights = trainer._compute_sample_weights(games_df, X_train, val_season=2025)

        ids_2022 = games_df[games_df["season"] == 2022]["game_id"]
        ids_2024 = games_df[games_df["season"] == 2024]["game_id"]
        w2022 = weights[X_train.index.isin(ids_2022)]
        w2024 = weights[X_train.index.isin(ids_2024)]
        assert w2024[0] > w2022[0]

    def test_halflife_parameter_affects_decay(self) -> None:
        games_df = _make_games_df(seasons=[2022, 2023, 2024])
        features = _make_features_df(games_df)
        X_train = features

        trainer = NHLModelTrainer(db=MagicMock())
        weights_fast = trainer._compute_sample_weights(
            games_df,
            X_train,
            val_season=2025,
            halflife=0.5,
        )
        weights_slow = trainer._compute_sample_weights(
            games_df,
            X_train,
            val_season=2025,
            halflife=3.0,
        )

        # With faster decay (smaller halflife), the ratio between
        # recent and old should be larger.
        ids_2022 = games_df[games_df["season"] == 2022]["game_id"]
        ids_2024 = games_df[games_df["season"] == 2024]["game_id"]

        ratio_fast = (
            weights_fast[X_train.index.isin(ids_2024)][0]
            / weights_fast[X_train.index.isin(ids_2022)][0]
        )
        ratio_slow = (
            weights_slow[X_train.index.isin(ids_2024)][0]
            / weights_slow[X_train.index.isin(ids_2022)][0]
        )
        assert ratio_fast > ratio_slow


# ---------------------------------------------------------------------------
# Tests: _extract_features_batch
# ---------------------------------------------------------------------------


class TestExtractFeaturesBatch:
    def test_returns_dataframe_with_features(self) -> None:
        games_df = _make_games_df(n_per_season=3, seasons=[2025])
        db = MockDB(games_df)
        trainer = NHLModelTrainer(db=db)
        supporting = _make_supporting_data()

        def _fake_extract(game, **kwargs):
            return {"feat_a": 1.0, "feat_b": 2.0}

        with mock_native_extractor("nhl") as MockExtractor:
            instance = MockExtractor.return_value
            instance.extract.side_effect = _fake_extract
            result = trainer._extract_features_batch(games_df, supporting)

        assert isinstance(result, pd.DataFrame)
        assert len(result) == 3
        assert "feat_a" in result.columns
        assert "feat_b" in result.columns

    def test_skips_failed_games(self) -> None:
        games_df = _make_games_df(n_per_season=4, seasons=[2025])
        db = MockDB(games_df)
        trainer = NHLModelTrainer(db=db)
        supporting = _make_supporting_data()

        call_count = [0]

        def _sometimes_fail(game, **kwargs):
            call_count[0] += 1
            if call_count[0] == 2:
                raise ValueError("boom")
            return {"feat_a": 1.0}

        with mock_native_extractor("nhl") as MockExtractor:
            instance = MockExtractor.return_value
            instance.extract.side_effect = _sometimes_fail
            result = trainer._extract_features_batch(games_df, supporting)

        assert len(result) == 3  # 4 total - 1 failed

    def test_all_fail_returns_empty(self) -> None:
        games_df = _make_games_df(n_per_season=2, seasons=[2025])
        db = MockDB(games_df)
        trainer = NHLModelTrainer(db=db)
        supporting = _make_supporting_data()

        with mock_native_extractor("nhl") as MockExtractor:
            instance = MockExtractor.return_value
            instance.extract.side_effect = RuntimeError("always fail")
            result = trainer._extract_features_batch(games_df, supporting)

        assert result.empty

    def test_game_id_is_index(self) -> None:
        games_df = _make_games_df(n_per_season=2, seasons=[2025])
        db = MockDB(games_df)
        trainer = NHLModelTrainer(db=db)
        supporting = _make_supporting_data()

        def _fake_extract(game, **kwargs):
            return {"feat_x": 3.14}

        with mock_native_extractor("nhl") as MockExtractor:
            instance = MockExtractor.return_value
            instance.extract.side_effect = _fake_extract
            result = trainer._extract_features_batch(games_df, supporting)

        assert result.index.name == "game_id"
        expected_ids = set(games_df["game_id"].values)
        assert set(result.index) == expected_ids


# ---------------------------------------------------------------------------
# Tests: _fit_with_early_stopping
# ---------------------------------------------------------------------------


class TestFitWithEarlyStopping:
    def test_normal_fit_succeeds(self) -> None:
        model = FakeXGBModel()
        X = pd.DataFrame({"a": [1, 2, 3]})
        y = pd.Series([0, 1, 0])

        NHLModelTrainer._fit_with_early_stopping(model, X, y, X, y, "test")
        assert model._fitted

    def test_falls_back_on_failure(self) -> None:
        model = MagicMock()
        model.fit.side_effect = [Exception("eval_set error"), None]

        X = pd.DataFrame({"a": [1, 2, 3]})
        y = pd.Series([0, 1, 0])

        NHLModelTrainer._fit_with_early_stopping(model, X, y, X, y, "test")

        assert model.fit.call_count == 2
        model.set_params.assert_called_once_with(early_stopping_rounds=None)

    def test_sample_weight_passed_through(self) -> None:
        model = MagicMock()
        X = pd.DataFrame({"a": [1, 2, 3]})
        y = pd.Series([0, 1, 0])
        w = np.array([1.0, 0.5, 0.8])

        NHLModelTrainer._fit_with_early_stopping(
            model,
            X,
            y,
            X,
            y,
            "test",
            sample_weight=w,
        )

        call_kwargs = model.fit.call_args
        assert call_kwargs.kwargs.get("sample_weight") is w or (
            len(call_kwargs.args) > 2 if call_kwargs.args else False
        )


# ---------------------------------------------------------------------------
# Tests: _tune_hyperparams
# ---------------------------------------------------------------------------


class TestTuneHyperparams:
    def test_returns_dict(self) -> None:
        games_df = _make_games_df(seasons=[2023, 2024, 2025])
        features = _make_features_df(games_df, n_features=5)
        targets = _make_targets(games_df)

        trainer = NHLModelTrainer(db=MagicMock())
        sample_weights = np.ones(len(features))

        with patch.dict("sys.modules", {"xgboost": FakeXGBModule}):
            result = trainer._tune_hyperparams(
                features,
                targets,
                games_df,
                val_season=2025,
                sample_weights=sample_weights,
            )

        assert isinstance(result, dict)

    def test_contains_grid_keys(self) -> None:
        games_df = _make_games_df(seasons=[2023, 2024, 2025])
        features = _make_features_df(games_df, n_features=5)
        targets = _make_targets(games_df)

        trainer = NHLModelTrainer(db=MagicMock())
        sample_weights = np.ones(len(features))

        with patch.dict("sys.modules", {"xgboost": FakeXGBModule}):
            result = trainer._tune_hyperparams(
                features,
                targets,
                games_df,
                val_season=2025,
                sample_weights=sample_weights,
            )

        # Should return params from the grid (or empty dict if no folds worked)
        if result:
            assert "max_depth" in result


# ---------------------------------------------------------------------------
# Tests: train() end-to-end
# ---------------------------------------------------------------------------


class TestTrainEndToEnd:
    @pytest.fixture()
    def trainer_and_dir(self, tmp_path):
        db = MockDB()
        output = tmp_path / "nhl_model"
        return NHLModelTrainer(db=db, output_dir=str(output)), output

    def test_train_produces_all_6_artifacts(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            trainer.train(seasons=[2024, 2025], val_season=2025)

        assert (output_dir / "win_prob_model.json").exists()
        assert (output_dir / "spread_model.json").exists()
        assert (output_dir / "total_model.json").exists()
        assert (output_dir / "feature_names.json").exists()
        assert (output_dir / "feature_importance.json").exists()
        assert (output_dir / "metadata.json").exists()

    def test_train_returns_metrics(self, trainer_and_dir) -> None:
        trainer, _ = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(seasons=[2024, 2025], val_season=2025)

        assert metrics["raw_primary_win_accuracy"] == 0.58
        assert 0.0 <= metrics["win_accuracy"] <= 1.0
        assert metrics["spread_mae"] == 1.2
        assert metrics["n_features"] == 10
        assert metrics["n_pruned"] == 0
        assert "n_val_es" in metrics
        assert "n_val_cal" in metrics
        assert metrics["n_val_es"] > 0
        assert metrics["n_val_cal"] > 0

    def test_metadata_json_contains_expected_keys(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            trainer.train(seasons=[2024, 2025], val_season=2025)

        meta = json.loads((output_dir / "metadata.json").read_text())
        assert meta["train_seasons"] == [2024, 2025]
        assert meta["val_season"] == 2025
        assert "training_time_seconds" in meta
        assert "n_train" in meta
        assert "n_val" in meta
        assert "hyperparams" in meta
        assert "puck_uncertainty" in meta

    def test_feature_names_json_matches_count(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df, n_features=15)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(seasons=[2024, 2025], val_season=2025)

        saved_names = json.loads((output_dir / "feature_names.json").read_text())
        assert len(saved_names) == metrics["n_features"]

    def test_feature_importance_json_sorted_descending(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            trainer.train(seasons=[2024, 2025], val_season=2025)

        importance = json.loads((output_dir / "feature_importance.json").read_text())
        values = list(importance.values())
        assert values == sorted(values, reverse=True)

    def test_train_with_pruning(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df, n_features=20)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(
                seasons=[2024, 2025],
                val_season=2025,
                min_feature_importance=0.06,
            )

        assert metrics["n_features_original"] == 20
        assert metrics["n_pruned"] > 0
        assert metrics["n_features"] < 20

        saved_names = json.loads((output_dir / "feature_names.json").read_text())
        assert len(saved_names) == metrics["n_features"]

    def test_train_with_tuning(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
            patch.object(trainer, "_tune_hyperparams") as mock_tune,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_tune.return_value = {"max_depth": 6}
            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(
                seasons=[2024, 2025],
                val_season=2025,
                tune=True,
            )

        mock_tune.assert_called_once()
        assert metrics["tuned_params"] == {"max_depth": 6}

    def test_train_raises_on_empty_games(self, trainer_and_dir) -> None:
        trainer, _ = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_query_completed_games", return_value=pd.DataFrame()),
        ):
            with pytest.raises(ValueError, match="No games found"):
                trainer.train(seasons=[2099], val_season=2099)

    def test_train_raises_on_empty_features(self, trainer_and_dir) -> None:
        trainer, _ = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch", return_value=pd.DataFrame()),
        ):
            with pytest.raises(ValueError, match="Feature extraction returned no data"):
                trainer.train(seasons=[2024, 2025], val_season=2025)

    def test_custom_hyperparams_override_defaults(self, trainer_and_dir) -> None:
        trainer, _ = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            custom = {"max_depth": 8, "learning_rate": 0.01}
            trainer.train(
                seasons=[2024, 2025],
                val_season=2025,
                hyperparams=custom,
            )

        meta = json.loads((trainer.output_dir / "metadata.json").read_text())
        assert meta["hyperparams"]["max_depth"] == 8
        assert meta["hyperparams"]["learning_rate"] == 0.01

    def test_train_with_mlflow_tracker(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir
        tracker = MagicMock()

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            trainer.train(
                seasons=[2024, 2025],
                val_season=2025,
                tracker=tracker,
            )

        tracker.log_params.assert_called_once()
        tracker.log_metrics.assert_called_once()
        tracker.log_feature_importance.assert_called_once()
        tracker.log_artifacts_dir.assert_called_once()

    def test_train_progress_callback_no_crash(self, trainer_and_dir) -> None:
        trainer, _ = trainer_and_dir

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            def progress_cb(current, total):
                pass

            # Should not raise
            trainer.train(
                seasons=[2024, 2025],
                val_season=2025,
                progress_cb=progress_cb,
            )

    def test_three_way_split_sizes(self, tmp_path) -> None:
        """Verify val is split into ~60% ES and ~40% calibration."""
        games_df = _make_games_df(n_per_season=20)
        db = MockDB(games_df)
        output_dir = tmp_path / "nhl_split"
        trainer = NHLModelTrainer(db=db, output_dir=str(output_dir))

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(seasons=[2024, 2025], val_season=2025)

        n_val = 20  # 20 games in val season
        n_val_es = metrics["n_val_es"]
        n_val_cal = metrics["n_val_cal"]

        expected_es = int(n_val * 0.6)
        assert n_val_es == expected_es
        assert n_val_cal == (n_val - expected_es) // 2
        assert n_val_es + n_val_cal + metrics["n_val_eval"] == n_val

    def test_output_dir_created_if_not_exists(self, trainer_and_dir) -> None:
        trainer, output_dir = trainer_and_dir
        assert not output_dir.exists()

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            trainer.train(seasons=[2024, 2025], val_season=2025)

        assert output_dir.exists()
        assert output_dir.is_dir()


# ---------------------------------------------------------------------------
# Tests: _save_artifacts indirectly (via train)
# ---------------------------------------------------------------------------


class TestSaveArtifacts:
    """Verify saved JSON file contents are correct."""

    @pytest.fixture()
    def trained_output(self, tmp_path):
        output = tmp_path / "nhl_artifacts"
        db = MockDB()
        trainer = NHLModelTrainer(db=db, output_dir=str(output))

        with (
            patch.dict("sys.modules", {"xgboost": FakeXGBModule}),
            patch.object(trainer, "_extract_features_batch") as mock_extract,
            patch("sibyl.domains.nhl.trainer.NHLModelTrainer._evaluate_models") as mock_eval,
        ):
            games_df = _make_games_df()
            features = _make_features_df(games_df, n_features=8)
            mock_extract.side_effect = fixture_feature_batch(trainer, "nhl", features)
            mock_eval.side_effect = _fake_eval

            metrics = trainer.train(seasons=[2024, 2025], val_season=2025)

        return output, metrics

    def test_feature_names_is_list(self, trained_output) -> None:
        output, _ = trained_output
        names = json.loads((output / "feature_names.json").read_text())
        assert isinstance(names, list)
        assert all(isinstance(n, str) for n in names)

    def test_feature_importance_is_dict_of_floats(self, trained_output) -> None:
        output, _ = trained_output
        importance = json.loads((output / "feature_importance.json").read_text())
        assert isinstance(importance, dict)
        assert all(isinstance(v, float) for v in importance.values())

    def test_metadata_metrics_match_returned(self, trained_output) -> None:
        output, metrics = trained_output
        meta = json.loads((output / "metadata.json").read_text())
        assert meta["metrics"]["win_accuracy"] == metrics["win_accuracy"]
        assert meta["metrics"]["spread_mae"] == metrics["spread_mae"]

    def test_model_json_files_not_empty(self, trained_output) -> None:
        output, _ = trained_output
        for name in ("win_prob_model.json", "spread_model.json", "total_model.json"):
            content = (output / name).read_text()
            assert len(content) > 0

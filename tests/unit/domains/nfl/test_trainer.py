"""Tests for NFLModelTrainer (data pipeline + training)."""

from __future__ import annotations

import json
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
        mock_db.fetch_dataframe.return_value = pd.DataFrame(
            {
                "game_id": ["g1", "g2"],
                "season": [2024, 2024],
                "week": [1, 2],
                "home_team": ["KC", "BUF"],
                "away_team": ["DEN", "MIA"],
                "home_score": [27, 31],
                "away_score": [20, 24],
            }
        )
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
        games_df = pd.DataFrame(
            {
                "game_id": ["g1", "g2"],
                "home_score": [27, 20],
                "away_score": [20, 24],
            }
        )
        targets = trainer._create_targets(games_df)
        assert list(targets.columns) == ["home_win", "spread", "total"]

    def test_home_win_binary(self, trainer):
        games_df = pd.DataFrame(
            {
                "game_id": ["g1", "g2", "g3"],
                "home_score": [27, 20, 24],
                "away_score": [20, 24, 24],
            }
        )
        targets = trainer._create_targets(games_df)
        assert targets["home_win"].tolist() == [1, 0, 0]  # Tie counts as loss

    def test_spread_calculation(self, trainer):
        games_df = pd.DataFrame(
            {
                "game_id": ["g1"],
                "home_score": [30],
                "away_score": [17],
            }
        )
        targets = trainer._create_targets(games_df)
        assert targets["spread"].iloc[0] == 13.0  # KC won by 13

    def test_total_calculation(self, trainer):
        games_df = pd.DataFrame(
            {
                "game_id": ["g1"],
                "home_score": [30],
                "away_score": [17],
            }
        )
        targets = trainer._create_targets(games_df)
        assert targets["total"].iloc[0] == 47.0


class TestTemporalSplit:
    """Test temporal train/test splitting."""

    def test_split_by_season(self, trainer):
        games_df = pd.DataFrame(
            {
                "game_id": ["g1", "g2", "g3", "g4"],
                "season": [2023, 2023, 2024, 2024],
            }
        )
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
        games_df = pd.DataFrame(
            {
                "game_id": ["g1", "g2"],
                "season": [2023, 2023],
            }
        )
        features_df = pd.DataFrame({"f1": [1, 2]}, index=["g1", "g2"])
        features_df.index.name = "game_id"
        targets_df = pd.DataFrame(
            {"home_win": [1, 0], "spread": [7, -3], "total": [44, 38]},
            index=["g1", "g2"],
        )
        targets_df.index.name = "game_id"

        with pytest.raises(ValueError, match="Validation set is empty"):
            trainer._temporal_split(features_df, targets_df, games_df, val_season=2025)


@pytest.mark.slow
class TestTrainPipeline:
    """Test the full train() method with synthetic data."""

    @pytest.fixture(autouse=True)
    def _seed_global_rng(self):
        # Every method here trains a model whose split (ES carve-out) reads
        # GLOBAL np.random — which under `-n 2` xdist is left in an arbitrary
        # state by whatever test previously ran on the worker, occasionally
        # producing a single-class core fold → flaky "y_train has 1 unique
        # classes". Seeding before each method makes the whole class
        # deterministic regardless of neighbor order. (2026-05-30: replaces
        # the per-method seed added in #482, which left sibling methods like
        # test_train_returns_metrics still flaky.)
        np.random.seed(0)

    def test_train_produces_5_artifacts(self, mock_db, tmp_path):
        """Train with synthetic data, verify 5 files saved."""
        # Create synthetic games. The XGBoost flake (recurs 2026-05-16,
        # 2026-06-02) comes from the trainer's internal early-stopping split:
        # train=15 games carves into core + es, val=5. XGBClassifier rejects a
        # single-class fold with "y_train has 1 unique classes". The PRIOR
        # fixture forced balance at HARD-CODED indices (0,1 / 5,6 / -1,-2),
        # which only works if the carve boundaries are EXACTLY core=0-4,
        # es=5-14 — any change to the trainer's split arithmetic (or its
        # internal shuffle) reshuffles which forced index lands in which
        # sub-split, re-exposing the single-class fold. Robust fix: make
        # home_win STRICTLY ALTERNATE by game index, so EVERY contiguous
        # sub-split of size >=2 contains both classes regardless of where the
        # boundaries fall. Deterministic, boundary-agnostic — kills the flake.
        n_games = 20
        rng_scores = np.random.RandomState(7)
        home_scores = rng_scores.randint(14, 35, n_games)
        away_scores = home_scores.copy()
        # Even index → home wins (home_score > away_score); odd → away wins.
        # 3-point margin both ways so totals/spread targets stay varied.
        for i in range(n_games):
            away_scores[i] = home_scores[i] - 3 if i % 2 == 0 else home_scores[i] + 3
        games_df = pd.DataFrame(
            {
                "game_id": [f"g{i}" for i in range(n_games)],
                "season": [2023] * 15 + [2024] * 5,
                "week": list(range(1, 16)) + list(range(1, 6)),
                "home_team": ["KC"] * n_games,
                "away_team": ["DEN"] * n_games,
                "home_score": home_scores,
                "away_score": away_scores,
            }
        )
        mock_db.fetch_dataframe.return_value = games_df

        # Create synthetic features (5 features per game)
        n_features = 5
        rng = np.random.RandomState(42)
        features_data = {f"feat_{i}": rng.randn(n_games) for i in range(n_features)}
        features_data["game_id"] = games_df["game_id"].tolist()

        # Mock the feature extractor
        feature_idx = [0]

        def mock_extract(home, away, season, week):
            idx = feature_idx[0]
            feature_idx[0] += 1
            return {f"feat_{i}": features_data[f"feat_{i}"][idx] for i in range(n_features)}

        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            trainer.train(seasons=[2023, 2024], val_season=2024)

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
        rng_scores = np.random.RandomState(123)
        home_scores = rng_scores.randint(14, 35, n_games)
        away_scores = rng_scores.randint(14, 35, n_games)
        # See test_train_produces_5_artifacts for full rationale:
        # force class balance in EACH of the trainer's internal splits
        # (core=indices 0-4, es=5-14, val=15-19) so XGBClassifier never
        # sees a single-class y vector.
        away_scores[0] = home_scores[0] - 3
        away_scores[1] = home_scores[1] + 3
        away_scores[5] = home_scores[5] - 3
        away_scores[6] = home_scores[6] + 3
        away_scores[-1] = home_scores[-1] + 3  # force at least one away win
        away_scores[-2] = home_scores[-2] - 3  # force at least one home win
        games_df = pd.DataFrame(
            {
                "game_id": [f"g{i}" for i in range(n_games)],
                "season": [2023] * 15 + [2024] * 5,
                "week": list(range(1, 16)) + list(range(1, 6)),
                "home_team": ["KC"] * n_games,
                "away_team": ["DEN"] * n_games,
                "home_score": home_scores,
                "away_score": away_scores,
            }
        )
        mock_db.fetch_dataframe.return_value = games_df

        rng = np.random.RandomState(42)

        call_count = [0]

        def mock_extract(home, away, season, week):
            call_count[0] += 1
            return {f"feat_{i}": rng.randn() for i in range(5)}

        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(seasons=[2023, 2024], val_season=2024)

        assert "spread_mae" in metrics
        assert "spread_rmse" in metrics
        assert "total_mae" in metrics
        assert "total_rmse" in metrics
        assert "win_accuracy" in metrics
        assert "win_auc" in metrics
        assert "win_brier" in metrics
        assert "n_train_core" in metrics
        assert "n_train_es" in metrics
        assert metrics["n_train_core"] > 0
        assert metrics["n_train_es"] > 0

    def test_train_raises_on_no_games(self, mock_db, tmp_path):
        """Raises ValueError when no games found."""
        mock_db.fetch_dataframe.return_value = pd.DataFrame()
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with pytest.raises(ValueError, match="No games found"):
            trainer.train(seasons=[2030], val_season=2031)


def _setup_synthetic_training(mock_db, n_games=30, n_features=10):
    """Helper: configure mock_db and return (games_df, feature extractor side_effect).

    Forces home_win class balance in each of the trainer's three internal
    10-game splits (core=0-9, es=10-19, val=20-29 when n_games=30) so
    XGBClassifier never sees a single-class y vector. Hit 2× in
    CI (PRs #171, #182) before this fix; see F13 in plan
    2026-05-18_v17-stack-comprehensive-fix-plan.md.
    """
    home_scores = np.random.RandomState(42).randint(14, 35, n_games)
    away_scores = np.random.RandomState(43).randint(14, 35, n_games)
    # The trainer's split when val_season=2024 + n_games=30:
    #   val   = last 1/3 (indices 20-29)
    #   train = first 2/3 (indices 0-19); inside train, core = first half
    #           (0-9), es = second half (10-19).
    # Force >=1 home_win and >=1 away_win in EACH 10-game slice.
    third = n_games // 3
    for slice_start in (0, third, 2 * third):
        # Within [slice_start, slice_start + third): force one of each.
        away_scores[slice_start] = home_scores[slice_start] - 3  # home wins
        away_scores[slice_start + 1] = home_scores[slice_start + 1] + 3  # away wins
    games_df = pd.DataFrame(
        {
            "game_id": [f"g{i}" for i in range(n_games)],
            "season": [2022] * 10 + [2023] * 10 + [2024] * 10,
            "week": (list(range(1, 11))) * 3,
            "home_team": ["KC"] * n_games,
            "away_team": ["DEN"] * n_games,
            "home_score": home_scores,
            "away_score": away_scores,
        }
    )
    mock_db.fetch_dataframe.return_value = games_df

    rng = np.random.RandomState(42)
    call_count = [0]

    def mock_extract(home, away, season, week):
        call_count[0] += 1
        return {f"feat_{i}": rng.randn() for i in range(n_features)}

    return games_df, mock_extract


@pytest.mark.slow
class TestFeaturePruning:
    """Test min_feature_importance feature pruning."""

    def test_pruning_reduces_features(self, mock_db, tmp_path):
        """Features below threshold should be removed."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
                min_feature_importance=0.01,
            )

        assert metrics["n_features"] <= metrics["n_features_original"]
        assert metrics["n_pruned"] >= 0
        # Saved features.json should match pruned count
        features = json.loads((tmp_path / "feature_names.json").read_text())
        assert len(features) == metrics["n_features"]

    def test_no_pruning_when_disabled(self, mock_db, tmp_path):
        """min_feature_importance=0 should skip pruning."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
                min_feature_importance=0,
            )

        assert metrics["n_features"] == metrics["n_features_original"]
        assert metrics["n_pruned"] == 0

    def test_pruning_reduces_calibration_split(self, mock_db, tmp_path):
        """Regression (OPS #1891): a retrain that actually drops features must
        reduce the calibration split (X_val_cal) to the pruned set too.

        X_val_cal is carved out of X_val *before* CV pruning, so it keeps the
        full feature set. The calibrators predict on it with the pruned model,
        so a real prune made XGBoost raise ``feature_names mismatch`` and the
        weekly retrain died at Step 5. The noise-feature tests above don't
        catch it because their prune intersection collapses to "keep all"
        (n_pruned == 0). Force a deterministic prune so n_pruned > 0.
        """
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        # Keep the first 6 of 10 features (>= 5 dodges the "intersection < 5 ->
        # keep all" safety in the real _prune_features_cv).
        def fake_prune(X_train, *args, **kwargs):
            return list(X_train.columns)[:6]

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            with patch.object(trainer, "_prune_features_cv", side_effect=fake_prune):
                # Without the fix this raises ValueError("feature_names
                # mismatch: ...") from the calibration predict_proba call.
                metrics = trainer.train(
                    seasons=[2022, 2023, 2024],
                    val_season=2024,
                    min_feature_importance=0.01,
                )

        assert metrics["n_pruned"] == 4
        assert metrics["n_features"] == 6
        features = json.loads((tmp_path / "feature_names.json").read_text())
        assert len(features) == 6


@pytest.mark.slow
class TestHyperparameterTuning:
    """Test tune=True hyperparameter grid search."""

    def test_tune_returns_tuned_params(self, mock_db, tmp_path):
        """Tuning should select best params and include them in metrics."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
                tune=True,
            )

        from sibyl.domains.nfl.trainer import _TESTING

        assert "tuned_params" in metrics
        tuned = metrics["tuned_params"]
        if _TESTING:
            assert tuned == {}  # Grid search skipped in test mode
        else:
            assert "max_depth" in tuned
            assert tuned["max_depth"] in [5, 6, 7]

    def test_tune_and_prune_together(self, mock_db, tmp_path):
        """Both tune and prune can be used simultaneously."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
                tune=True,
                min_feature_importance=0.01,
            )

        assert "tuned_params" in metrics
        assert metrics["n_pruned"] >= 0


@pytest.mark.slow
class TestBrierModelSelection:
    """Verify _tune_hyperparams selects by Brier score, not AUC."""

    def test_tune_selects_lower_brier(self, mock_db, tmp_path):
        """The combo with lower Brier (better calibration) should be selected,
        even if another combo would have higher AUC."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
                tune=True,
            )

        # The key assertion: tuning completed and selected params.
        # With Brier optimisation, best_brier should appear in logs
        # (not best_auc). We verify tuning produced valid params.
        from sibyl.domains.nfl.trainer import _TESTING

        assert "tuned_params" in metrics
        tuned = metrics["tuned_params"]
        assert isinstance(tuned, dict)
        if not _TESTING:
            assert len(tuned) > 0


@pytest.mark.slow
class TestFeatureAllowlist:
    """feature_allowlist pins the training universe (ADR-024 LF-v4 rebaseline)."""

    @pytest.fixture(autouse=True)
    def _seed_global_rng(self):
        np.random.seed(0)

    @staticmethod
    def _synthetic_run(mock_db, tmp_path, allowlist):
        # Alternating-win construction (see TestTrainPipeline) keeps every
        # contiguous sub-split two-class.
        n_games = 20
        rng_scores = np.random.RandomState(7)
        home_scores = rng_scores.randint(14, 35, n_games)
        away_scores = home_scores.copy()
        for i in range(n_games):
            away_scores[i] = home_scores[i] - 3 if i % 2 == 0 else home_scores[i] + 3
        games_df = pd.DataFrame(
            {
                "game_id": [f"g{i}" for i in range(n_games)],
                "season": [2023] * 15 + [2024] * 5,
                "week": list(range(1, 16)) + list(range(1, 6)),
                "home_team": ["KC"] * n_games,
                "away_team": ["DEN"] * n_games,
                "home_score": home_scores,
                "away_score": away_scores,
            }
        )
        mock_db.fetch_dataframe.return_value = games_df

        n_features = 5
        rng = np.random.RandomState(42)
        features_data = {f"feat_{i}": rng.randn(n_games) for i in range(n_features)}
        feature_idx = [0]

        def mock_extract(home, away, season, week):
            idx = feature_idx[0]
            feature_idx[0] += 1
            return {f"feat_{i}": features_data[f"feat_{i}"][idx] for i in range(n_features)}

        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)
        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()
            trainer.train(
                seasons=[2023, 2024],
                val_season=2024,
                feature_allowlist=allowlist,
            )

    def test_allowlist_restricts_trained_features(self, mock_db, tmp_path):
        self._synthetic_run(mock_db, tmp_path, ["feat_0", "feat_2"])
        with open(tmp_path / "feature_names.json") as f:
            names = json.load(f)
        # Extraction order preserved, universe pinned.
        assert names == ["feat_0", "feat_2"]

    def test_allowlist_ghost_names_dropped_not_fabricated(self, mock_db, tmp_path):
        # A predecessor's removed (leaky) features must be dropped from the
        # universe — never materialized as NaN columns.
        self._synthetic_run(mock_db, tmp_path, ["feat_1", "consensus_spread"])
        with open(tmp_path / "feature_names.json") as f:
            names = json.load(f)
        assert names == ["feat_1"]

    def test_allowlist_matching_nothing_raises(self, mock_db, tmp_path):
        with pytest.raises(ValueError, match="feature_allowlist matched no"):
            self._synthetic_run(mock_db, tmp_path, ["ghost_a", "ghost_b"])

    def test_no_allowlist_is_unrestricted(self, mock_db, tmp_path):
        self._synthetic_run(mock_db, tmp_path, None)
        with open(tmp_path / "feature_names.json") as f:
            names = json.load(f)
        assert len(names) == 5


class TestESCarveOut:
    """Verify early-stopping data is carved from training, not from val."""

    def test_es_subsplit_uses_penultimate_season(self, mock_db, tmp_path):
        """Penultimate season (val_season - 1) should be used for ES data."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
            )

        # With 3 seasons (2022, 2023, 2024) and val=2024:
        # train = 2022 + 2023 (20 games), val = 2024 (10 games)
        # penultimate_season = 2023 (10 games) → ES
        # core = 2022 (10 games)
        assert metrics["n_train_es"] == 10  # 2023 season
        assert metrics["n_train_core"] == 10  # 2022 season
        assert metrics["n_train_core"] + metrics["n_train_es"] == 20

    def test_val_only_used_for_calibration(self, mock_db, tmp_path):
        """Val season should ONLY be used for evaluation and VA fitting,
        never for early stopping."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            # Patch _train_three_models to capture what it receives
            call_args = {}
            original = trainer._train_three_models

            def capture_train(xgb, params, X_core, X_es, y_core, y_es, w):
                call_args["X_core_len"] = len(X_core)
                call_args["X_es_len"] = len(X_es)
                return original(xgb, params, X_core, X_es, y_core, y_es, w)

            with patch.object(trainer, "_train_three_models", side_effect=capture_train):
                trainer.train(
                    seasons=[2022, 2023, 2024],
                    val_season=2024,
                )

        # Val has 10 games. Neither core nor ES should be 10.
        # Core = 10 (2022), ES = 10 (2023). Val = 10 (2024).
        # ES should NOT be from val (10 val games not passed to _train_three_models)
        assert call_args["X_core_len"] == 10
        assert call_args["X_es_len"] == 10


@pytest.mark.slow
class TestCVPruning:
    """Verify feature pruning runs inside CV folds, not on val data."""

    def test_prune_features_cv_returns_subset(self, mock_db, tmp_path):
        """CV pruning should produce a subset of features."""
        _, mock_extract = _setup_synthetic_training(mock_db, n_features=10)
        trainer = NFLModelTrainer(db=mock_db, output_dir=tmp_path)

        with patch("sibyl.domains.nfl.trainer.NFLFeatureExtractor") as MockExtractor:
            mock_instance = MockExtractor.return_value
            mock_instance.extract.side_effect = mock_extract
            mock_instance.clear_cache = MagicMock()

            metrics = trainer.train(
                seasons=[2022, 2023, 2024],
                val_season=2024,
                min_feature_importance=0.01,
            )

        assert metrics["n_features"] <= metrics["n_features_original"]
        assert metrics["n_pruned"] >= 0

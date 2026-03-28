"""Tests for the LambdaMART listwise ranker.

XGBoost's ranking objectives can segfault when multiple pytest-xdist workers
train concurrently (OpenMP threading conflict).  Setting OMP_NUM_THREADS=1
prevents XGBoost from spawning internal threads that collide across workers.
"""

from __future__ import annotations

import os

os.environ.setdefault("OMP_NUM_THREADS", "1")

import numpy as np
import pytest

from sibyl.domains.equities.listwise_ranker import (
    ListwiseRanker,
    ListwiseRankerConfig,
    RankingResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _synthetic_dataset(
    n_dates: int = 5,
    n_stocks: int = 10,
    n_features: int = 4,
    *,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray, list[int]]:
    """Create a small synthetic ranking dataset.

    Returns (X, y_rank, groups) where y_rank is in [0, 4] and every
    group has ``n_stocks`` items.
    """
    rng = np.random.RandomState(seed)
    total = n_dates * n_stocks
    X = rng.randn(total, n_features).astype(np.float32)
    y_rank = rng.randint(0, 5, size=total).astype(np.float32)
    groups = [n_stocks] * n_dates
    return X, y_rank, groups


# ===================================================================
# TestListwiseRankerConfig
# ===================================================================


class TestListwiseRankerConfig:
    def test_defaults(self):
        cfg = ListwiseRankerConfig()
        assert cfg.objective == "rank:pairwise"
        assert cfg.n_quintiles == 5
        assert cfg.long_quintile == 0
        assert cfg.short_quintile == 4
        assert cfg.n_estimators == 200
        assert cfg.max_depth == 4
        assert cfg.learning_rate == 0.05
        assert cfg.eval_metric == "ndcg@5"
        assert cfg.early_stopping_rounds == 20

    def test_custom_values(self):
        cfg = ListwiseRankerConfig(
            objective="rank:ndcg",
            n_quintiles=10,
            long_quintile=0,
            short_quintile=9,
            n_estimators=50,
            max_depth=3,
            learning_rate=0.1,
            eval_metric="ndcg@10",
            early_stopping_rounds=5,
        )
        assert cfg.objective == "rank:ndcg"
        assert cfg.n_quintiles == 10
        assert cfg.short_quintile == 9
        assert cfg.n_estimators == 50
        assert cfg.learning_rate == 0.1

    def test_frozen(self):
        cfg = ListwiseRankerConfig()
        with pytest.raises(AttributeError):
            cfg.objective = "rank:ndcg"  # type: ignore[misc]


# ===================================================================
# TestTrain
# ===================================================================


class TestTrain:
    def test_basic_training(self):
        ranker = ListwiseRanker(ListwiseRankerConfig(n_estimators=10))
        X, y, groups = _synthetic_dataset()
        model = ranker.train(X, y, groups)
        assert model is not None
        assert ranker._model is model

    def test_training_with_validation(self):
        cfg = ListwiseRankerConfig(n_estimators=30, early_stopping_rounds=5)
        ranker = ListwiseRanker(cfg)
        X_tr, y_tr, g_tr = _synthetic_dataset(n_dates=5, seed=42)
        X_val, y_val, g_val = _synthetic_dataset(n_dates=3, seed=99)
        model = ranker.train(X_tr, y_tr, g_tr, X_val=X_val, y_val=y_val, groups_val=g_val)
        assert model is not None

    def test_ndcg_objective(self):
        cfg = ListwiseRankerConfig(objective="rank:ndcg", n_estimators=10)
        ranker = ListwiseRanker(cfg)
        X, y, groups = _synthetic_dataset()
        model = ranker.train(X, y, groups)
        assert model is not None


# ===================================================================
# TestPredictRanks
# ===================================================================


class TestPredictRanks:
    def test_predict_shape(self):
        ranker = ListwiseRanker(ListwiseRankerConfig(n_estimators=10))
        X, y, groups = _synthetic_dataset()
        ranker.train(X, y, groups)
        scores = ranker.predict_ranks(X)
        assert scores.shape == (len(y),)

    def test_predict_on_new_data(self):
        ranker = ListwiseRanker(ListwiseRankerConfig(n_estimators=10))
        X_tr, y_tr, g_tr = _synthetic_dataset(seed=42)
        ranker.train(X_tr, y_tr, g_tr)

        rng = np.random.RandomState(123)
        X_new = rng.randn(20, 4).astype(np.float32)
        scores = ranker.predict_ranks(X_new)
        assert scores.shape == (20,)
        assert np.all(np.isfinite(scores))

    def test_predict_without_training_raises(self):
        ranker = ListwiseRanker()
        with pytest.raises(RuntimeError, match="not trained"):
            ranker.predict_ranks(np.zeros((5, 3)))


# ===================================================================
# TestAssignQuintiles
# ===================================================================


class TestAssignQuintiles:
    def test_known_scores(self):
        ranker = ListwiseRanker()
        # 10 items with descending scores → Q0 gets the highest
        scores = np.array([10.0, 9.0, 8.0, 7.0, 6.0, 5.0, 4.0, 3.0, 2.0, 1.0])
        tickers = [f"T{i}" for i in range(10)]
        result = ranker.assign_quintiles(scores, tickers)

        assert isinstance(result, RankingResult)
        assert len(result.quintile_assignments) == 10
        # Top 2 should be Q0 (long), bottom 2 should be Q4 (short)
        assert result.quintile_assignments[0] == 0
        assert result.quintile_assignments[1] == 0
        assert result.quintile_assignments[8] == 4
        assert result.quintile_assignments[9] == 4
        assert "T0" in result.long_tickers
        assert "T9" in result.short_tickers

    def test_long_short_lists(self):
        ranker = ListwiseRanker()
        scores = np.arange(20, 0, -1, dtype=float)
        tickers = [f"S{i}" for i in range(20)]
        result = ranker.assign_quintiles(scores, tickers)

        # 20 items / 5 quintiles = 4 per quintile
        assert len(result.long_tickers) == 4
        assert len(result.short_tickers) == 4
        assert result.long_tickers == ["S0", "S1", "S2", "S3"]
        assert result.short_tickers == ["S16", "S17", "S18", "S19"]

    def test_empty_input(self):
        ranker = ListwiseRanker()
        result = ranker.assign_quintiles(np.array([]), [])
        assert len(result.long_tickers) == 0
        assert len(result.short_tickers) == 0
        assert result.ndcg_score == 0.0
        assert result.rank_ic == 0.0

    def test_rank_ic_perfect(self):
        """Monotonically descending scores → high rank IC."""
        ranker = ListwiseRanker()
        scores = np.arange(50, 0, -1, dtype=float)
        tickers = [f"T{i}" for i in range(50)]
        result = ranker.assign_quintiles(scores, tickers)
        # Scores are perfectly ordered ⇒ rank IC should be very high
        assert result.rank_ic > 0.95

    def test_single_item(self):
        ranker = ListwiseRanker()
        result = ranker.assign_quintiles(np.array([5.0]), ["ONLY"])
        assert result.quintile_assignments[0] == 0
        assert result.long_tickers == ["ONLY"]
        assert result.rank_ic == 0.0


# ===================================================================
# TestComputeNDCG
# ===================================================================


class TestComputeNDCG:
    def test_perfect_ranking(self):
        y_true = np.array([3.0, 2.0, 1.0, 0.0])
        y_pred = np.array([10.0, 5.0, 2.0, 0.0])  # same order
        ndcg = ListwiseRanker.compute_ndcg(y_true, y_pred, k=4)
        assert ndcg == pytest.approx(1.0)

    def test_inverse_ranking(self):
        y_true = np.array([3.0, 2.0, 1.0, 0.0])
        y_pred = np.array([0.0, 1.0, 2.0, 3.0])  # reversed
        ndcg = ListwiseRanker.compute_ndcg(y_true, y_pred, k=4)
        assert 0.0 < ndcg < 1.0

    def test_all_same_relevance(self):
        y_true = np.array([1.0, 1.0, 1.0, 1.0])
        y_pred = np.array([4.0, 3.0, 2.0, 1.0])
        ndcg = ListwiseRanker.compute_ndcg(y_true, y_pred, k=4)
        # All items have equal relevance → any ordering is ideal
        assert ndcg == pytest.approx(1.0)

    def test_k_equals_one(self):
        y_true = np.array([0.0, 0.0, 0.0, 3.0])
        y_pred = np.array([1.0, 2.0, 3.0, 10.0])  # best item ranked first
        ndcg = ListwiseRanker.compute_ndcg(y_true, y_pred, k=1)
        assert ndcg == pytest.approx(1.0)

    def test_empty_arrays(self):
        ndcg = ListwiseRanker.compute_ndcg(np.array([]), np.array([]), k=5)
        assert ndcg == 0.0

    def test_all_zero_relevance(self):
        y_true = np.zeros(5)
        y_pred = np.arange(5, dtype=float)
        ndcg = ListwiseRanker.compute_ndcg(y_true, y_pred, k=5)
        # All relevance 0 → IDCG is 0 → return 0.0
        assert ndcg == 0.0

    def test_k_larger_than_n(self):
        y_true = np.array([2.0, 1.0])
        y_pred = np.array([5.0, 1.0])
        ndcg = ListwiseRanker.compute_ndcg(y_true, y_pred, k=100)
        assert ndcg == pytest.approx(1.0)


# ===================================================================
# TestEvaluate
# ===================================================================


class TestEvaluate:
    def test_evaluate_returns_metrics(self):
        ranker = ListwiseRanker(ListwiseRankerConfig(n_estimators=10))
        X_tr, y_tr, g_tr = _synthetic_dataset(n_dates=5, seed=42)
        model = ranker.train(X_tr, y_tr, g_tr)

        X_val, y_val, g_val = _synthetic_dataset(n_dates=3, seed=99)
        metrics = ranker.evaluate(model, X_val, y_val, g_val)

        assert "ndcg" in metrics
        assert "rank_ic" in metrics
        assert "long_short_return" in metrics
        assert 0.0 <= metrics["ndcg"] <= 1.0

    def test_evaluate_single_group(self):
        ranker = ListwiseRanker(ListwiseRankerConfig(n_estimators=10))
        X, y, groups = _synthetic_dataset(n_dates=3, seed=42)
        model = ranker.train(X, y, groups)

        X_val, y_val, g_val = _synthetic_dataset(n_dates=1, seed=77)
        metrics = ranker.evaluate(model, X_val, y_val, g_val)
        assert isinstance(metrics["ndcg"], float)


# ===================================================================
# TestEdgeCases
# ===================================================================


class TestEdgeCases:
    def test_all_same_scores(self):
        ranker = ListwiseRanker()
        scores = np.ones(10)
        tickers = [f"T{i}" for i in range(10)]
        result = ranker.assign_quintiles(scores, tickers)
        assert len(result.quintile_assignments) == 10
        # All quintiles should still be assigned
        assert set(result.quintile_assignments).issubset(set(range(5)))

    def test_two_items(self):
        ranker = ListwiseRanker()
        scores = np.array([10.0, 1.0])
        result = ranker.assign_quintiles(scores, ["HI", "LO"])
        assert result.quintile_assignments[0] == 0
        # With 2 items and 5 quintiles, second item gets quintile 2
        # (idx=1, 1*5//2 = 2)
        assert result.quintile_assignments[1] >= 1

    def test_large_group_training(self):
        """Train with one big group (50 stocks, 1 date)."""
        ranker = ListwiseRanker(ListwiseRankerConfig(n_estimators=10))
        X, y, groups = _synthetic_dataset(n_dates=1, n_stocks=50)
        model = ranker.train(X, y, groups)
        assert model is not None
        scores = ranker.predict_ranks(X)
        assert scores.shape == (50,)

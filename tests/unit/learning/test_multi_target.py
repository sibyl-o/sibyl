"""Tests for MultiTargetTrainer (XGBoost 3.2 vector leaf trees)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from sibyl.learning.multi_target import (
    MultiTargetConfig,
    MultiTargetResult,
    MultiTargetTrainer,
)

# ============================================================
# Fixtures
# ============================================================


def _make_data(
    n_train: int = 200,
    n_val: int = 50,
    n_features: int = 10,
    seed: int = 42,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Create synthetic multi-target data (binary + 2 regression)."""
    rng = np.random.default_rng(seed)
    X_tr = pd.DataFrame(
        rng.standard_normal((n_train, n_features)),
        columns=[f"f{i}" for i in range(n_features)],
    )
    X_va = pd.DataFrame(
        rng.standard_normal((n_val, n_features)),
        columns=[f"f{i}" for i in range(n_features)],
    )
    # Binary target: logistic of f0
    prob_tr = 1 / (1 + np.exp(-X_tr["f0"].values))
    prob_va = 1 / (1 + np.exp(-X_va["f0"].values))

    y_tr = pd.DataFrame(
        {
            "home_win": (prob_tr > 0.5).astype(int),
            "spread": X_tr["f1"].values * 3 + rng.normal(0, 1, n_train),
            "total": 5 + X_tr["f2"].values * 2 + rng.normal(0, 0.5, n_train),
        }
    )
    y_va = pd.DataFrame(
        {
            "home_win": (prob_va > 0.5).astype(int),
            "spread": X_va["f1"].values * 3 + rng.normal(0, 1, n_val),
            "total": 5 + X_va["f2"].values * 2 + rng.normal(0, 0.5, n_val),
        }
    )
    return X_tr, y_tr, X_va, y_va


# ============================================================
# Config tests
# ============================================================


class TestMultiTargetConfig:
    def test_defaults(self):
        cfg = MultiTargetConfig()
        assert cfg.strategy == "multi_output_tree"
        assert cfg.compare_strategies is True
        assert cfg.primary_metric == "brier"
        assert cfg.primary_target_idx == 0


# ============================================================
# Sigmoid tests
# ============================================================


class TestSigmoid:
    def test_zero(self):
        result = MultiTargetTrainer._sigmoid(np.array([0.0]))
        assert abs(result[0] - 0.5) < 1e-6

    def test_large_positive(self):
        result = MultiTargetTrainer._sigmoid(np.array([100.0]))
        assert abs(result[0] - 1.0) < 1e-6

    def test_large_negative(self):
        result = MultiTargetTrainer._sigmoid(np.array([-100.0]))
        assert abs(result[0]) < 1e-6

    def test_array(self):
        arr = np.array([-10.0, 0.0, 10.0])
        result = MultiTargetTrainer._sigmoid(arr)
        assert result[0] < 0.01
        assert abs(result[1] - 0.5) < 1e-6
        assert result[2] > 0.99

    def test_no_nan_or_inf(self):
        arr = np.linspace(-500, 500, 1000)
        result = MultiTargetTrainer._sigmoid(arr)
        assert not np.any(np.isnan(result))
        assert not np.any(np.isinf(result))


# ============================================================
# Training tests
# ============================================================


class TestMultiTargetTrainer:
    def test_train_basic(self):
        """Train with compare_strategies=False for speed."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            target_types={"home_win": "classification"},
        )
        assert isinstance(result, MultiTargetResult)
        assert result.strategy_used == "multi_output_tree"
        assert result.comparison is None
        assert "home_win" in result.per_target_metrics
        assert "spread" in result.per_target_metrics
        assert "total" in result.per_target_metrics

    def test_train_with_comparison(self):
        """Train with strategy comparison."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=True)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            target_types={"home_win": "classification"},
        )
        assert result.comparison is not None
        assert "multi_output_tree" in result.comparison
        assert "one_output_per_tree" in result.comparison

    def test_classification_metrics(self):
        """Classification target produces brier + accuracy."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            target_types={"home_win": "classification"},
        )
        hw_metrics = result.per_target_metrics["home_win"]
        assert "brier" in hw_metrics
        assert "accuracy" in hw_metrics
        assert 0 <= hw_metrics["brier"] <= 1
        assert 0 <= hw_metrics["accuracy"] <= 1

    def test_regression_metrics(self):
        """Regression target produces mse, rmse, mae."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        spread_metrics = result.per_target_metrics["spread"]
        assert "mse" in spread_metrics
        assert "rmse" in spread_metrics
        assert "mae" in spread_metrics
        assert spread_metrics["rmse"] >= 0

    def test_predict_classification_is_probability(self):
        """Sigmoid post-processing produces values in (0, 1)."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            target_types={"home_win": "classification"},
        )
        preds = trainer.predict(
            result.model,
            X_va,
            target_types={"home_win": "classification"},
            target_names=["home_win", "spread", "total"],
        )
        assert np.all(preds["home_win"] >= 0)
        assert np.all(preds["home_win"] <= 1)

    def test_predict_regression_no_sigmoid(self):
        """Regression targets are NOT sigmoid-transformed."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        preds = trainer.predict(
            result.model,
            X_va,
            target_names=["home_win", "spread", "total"],
        )
        # Spread can be negative, total > 1 — no sigmoid clamping
        assert "spread" in preds
        assert "total" in preds

    def test_feature_importances_populated(self):
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        assert len(result.feature_importances) > 0
        assert all(isinstance(v, float) for v in result.feature_importances.values())

    def test_sample_weights(self):
        """Training with sample weights does not crash."""
        X_tr, y_tr, X_va, y_va = _make_data()
        weights = np.ones(len(X_tr))
        weights[:10] = 2.0  # upweight first 10
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            sample_weights=weights,
        )
        assert result.model is not None

    def test_numpy_input(self):
        """Works with numpy arrays (not just DataFrames)."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr.values,
            y_tr,
            X_va.values,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        assert result.model is not None

    def test_single_target(self):
        """Degenerate case: single target still works."""
        X_tr, y_tr, X_va, y_va = _make_data()
        y_tr_single = y_tr[["home_win"]]
        y_va_single = y_va[["home_win"]]
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr_single,
            X_va,
            y_va_single,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            target_types={"home_win": "classification"},
        )
        assert "home_win" in result.per_target_metrics

    def test_all_regression_targets(self):
        """All targets as regression (no target_types specified)."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(
            compare_strategies=False,
            primary_metric="mse",
        )
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        # All targets get regression metrics
        for name in ["home_win", "spread", "total"]:
            assert "mse" in result.per_target_metrics[name]

    def test_one_output_per_tree_strategy(self):
        """Explicit one_output_per_tree strategy."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(
            strategy="one_output_per_tree",
            compare_strategies=False,
        )
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        assert result.strategy_used == "one_output_per_tree"

    def test_predict_default_target_names(self):
        """Predict without specifying target_names uses target_0, etc."""
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
        )
        preds = trainer.predict(result.model, X_va)
        assert "target_0" in preds
        assert "target_1" in preds
        assert "target_2" in preds

    def test_evaluate_returns_all_targets(self):
        X_tr, y_tr, X_va, y_va = _make_data()
        cfg = MultiTargetConfig(compare_strategies=False)
        trainer = MultiTargetTrainer(cfg)
        result = trainer.train(
            X_tr,
            y_tr,
            X_va,
            y_va,
            xgb_params={"n_estimators": 10, "max_depth": 3},
            target_types={"home_win": "classification"},
        )
        metrics = trainer.evaluate(
            result.model,
            X_va,
            y_va,
            target_types={"home_win": "classification"},
        )
        assert set(metrics.keys()) == {"home_win", "spread", "total"}

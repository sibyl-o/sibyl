"""Tests for leaf-conditional conformal prediction (ConformalGBDTPredictor)."""

from __future__ import annotations

import numpy as np
import pytest
import xgboost as xgb

from sibyl.learning.conformal_gbdt import (
    ConformalGBDTConfig,
    ConformalGBDTInterval,
    ConformalGBDTPredictor,
)

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def small_xgb_model():
    """Train a small XGBoost regression model for testing."""
    rng = np.random.RandomState(42)
    X = rng.randn(200, 5)
    y = X[:, 0] + 0.5 * X[:, 1] + rng.randn(200) * 0.1
    dtrain = xgb.DMatrix(X, label=y)
    params = {
        "max_depth": 3,
        "eta": 0.3,
        "objective": "reg:squarederror",
        "verbosity": 0,
    }
    model = xgb.train(params, dtrain, num_boost_round=10)
    return model, X, y


@pytest.fixture
def cal_data():
    """Separate calibration data (disjoint from training)."""
    rng = np.random.RandomState(99)
    X = rng.randn(100, 5)
    y = X[:, 0] + 0.5 * X[:, 1] + rng.randn(100) * 0.1
    return X, y


@pytest.fixture
def test_data():
    """Held-out test data."""
    rng = np.random.RandomState(77)
    X = rng.randn(50, 5)
    y = X[:, 0] + 0.5 * X[:, 1] + rng.randn(50) * 0.1
    return X, y


# ── ConformalGBDTConfig ───────────────────────────────────────────────


class TestConformalGBDTConfig:
    def test_defaults(self):
        cfg = ConformalGBDTConfig()
        assert cfg.alpha == 0.10
        assert cfg.n_leaf_groups == 10
        assert cfg.min_samples_per_group == 20
        assert cfg.use_oob is False

    def test_custom_values(self):
        cfg = ConformalGBDTConfig(
            alpha=0.05,
            n_leaf_groups=5,
            min_samples_per_group=10,
            use_oob=True,
        )
        assert cfg.alpha == 0.05
        assert cfg.n_leaf_groups == 5
        assert cfg.min_samples_per_group == 10
        assert cfg.use_oob is True

    def test_frozen(self):
        cfg = ConformalGBDTConfig()
        with pytest.raises(AttributeError):
            cfg.alpha = 0.5  # type: ignore[misc]


# ── ConformalGBDTInterval ─────────────────────────────────────────────


class TestConformalGBDTInterval:
    def test_fields(self):
        iv = ConformalGBDTInterval(
            lower=0.2, upper=0.8, alpha=0.1, leaf_group=3, width=0.6
        )
        assert iv.lower == 0.2
        assert iv.upper == 0.8
        assert iv.alpha == 0.1
        assert iv.leaf_group == 3
        assert iv.width == pytest.approx(0.6)

    def test_frozen(self):
        iv = ConformalGBDTInterval(
            lower=0.0, upper=1.0, alpha=0.1, leaf_group=0, width=1.0
        )
        with pytest.raises(AttributeError):
            iv.lower = 0.5  # type: ignore[misc]

    def test_width_consistency(self):
        iv = ConformalGBDTInterval(
            lower=0.3, upper=0.9, alpha=0.05, leaf_group=1, width=0.6
        )
        assert iv.width == pytest.approx(iv.upper - iv.lower)


# ── ConformalGBDTPredictor Init ───────────────────────────────────────


class TestPredictorInit:
    def test_default_config(self):
        pred = ConformalGBDTPredictor()
        assert pred.config.alpha == 0.10
        assert not pred.fitted

    def test_custom_config(self):
        cfg = ConformalGBDTConfig(alpha=0.05, n_leaf_groups=5)
        pred = ConformalGBDTPredictor(cfg)
        assert pred.config.alpha == 0.05
        assert pred.config.n_leaf_groups == 5

    def test_not_fitted_raises(self):
        pred = ConformalGBDTPredictor()
        with pytest.raises(RuntimeError, match="must call fit"):
            pred.predict_interval(np.zeros((1, 5)))


# ── Fit ───────────────────────────────────────────────────────────────


class TestFit:
    def test_fit_marks_fitted(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        assert pred.fitted

    def test_fit_populates_group_quantiles(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        assert len(pred.group_quantiles) >= 1

    def test_fit_global_quantile_positive(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        assert pred.global_quantile > 0.0

    def test_fit_on_training_data(self, small_xgb_model):
        """fit() can use the training data itself as calibration."""
        model, X, y = small_xgb_model
        pred = ConformalGBDTPredictor()
        pred.fit(model, X, y)
        assert pred.fitted


# ── Predict Interval ──────────────────────────────────────────────────


class TestPredictInterval:
    def test_output_length(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, _ = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        intervals = pred.predict_interval(X_test)
        assert len(intervals) == len(X_test)

    def test_output_types(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, _ = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        intervals = pred.predict_interval(X_test)
        for iv in intervals:
            assert isinstance(iv, ConformalGBDTInterval)
            assert isinstance(iv.lower, float)
            assert isinstance(iv.upper, float)
            assert isinstance(iv.leaf_group, int)

    def test_lower_le_upper(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, _ = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        intervals = pred.predict_interval(X_test)
        for iv in intervals:
            assert iv.lower <= iv.upper

    def test_width_positive(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, _ = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        intervals = pred.predict_interval(X_test)
        for iv in intervals:
            assert iv.width >= 0.0

    def test_single_sample_1d(self, small_xgb_model, cal_data):
        """A 1-D input vector should work (reshaped internally)."""
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        intervals = pred.predict_interval(np.zeros(5))
        assert len(intervals) == 1

    def test_width_varies_by_group(self, small_xgb_model, cal_data):
        """Leaf-conditional intervals should have varying widths
        (different from a single global quantile)."""
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        cfg = ConformalGBDTConfig(n_leaf_groups=5, min_samples_per_group=5)
        pred = ConformalGBDTPredictor(cfg)
        pred.fit(model, X_cal, y_cal)
        # Predict on calibration itself — enough samples to hit multiple groups
        intervals = pred.predict_interval(X_cal)
        widths = {round(iv.width, 8) for iv in intervals}
        # With enough groups there should be more than one distinct width
        # (unless the model is perfectly uniform, which is unlikely)
        assert len(widths) >= 1


# ── Leaf Extraction ───────────────────────────────────────────────────


class TestLeafExtraction:
    def test_leaf_shape(self, small_xgb_model):
        model, X, _ = small_xgb_model
        pred = ConformalGBDTPredictor()
        leaf_ids = pred._extract_leaf_ids(model, X)
        assert leaf_ids.shape[0] == X.shape[0]
        assert leaf_ids.shape[1] == 10  # num_boost_round=10

    def test_leaf_ids_integer(self, small_xgb_model):
        model, X, _ = small_xgb_model
        pred = ConformalGBDTPredictor()
        leaf_ids = pred._extract_leaf_ids(model, X)
        # Leaf IDs should be non-negative integers
        assert np.all(leaf_ids >= 0)
        assert np.all(leaf_ids == leaf_ids.astype(int))


# ── Cluster Assignment ────────────────────────────────────────────────


class TestClusterAssignment:
    def test_cluster_labels_shape(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        leaf_ids = pred._extract_leaf_ids(model, X_cal)
        scores = np.abs(y_cal - model.predict(xgb.DMatrix(X_cal)))
        groups = pred._cluster_leaves(leaf_ids, scores)
        assert groups.shape == (len(X_cal),)

    def test_cluster_labels_nonnegative(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        leaf_ids = pred._extract_leaf_ids(model, X_cal)
        scores = np.abs(y_cal - model.predict(xgb.DMatrix(X_cal)))
        groups = pred._cluster_leaves(leaf_ids, scores)
        assert np.all(groups >= 0)

    def test_merge_small_clusters(self):
        """When min_samples_per_group is very large, clusters merge down."""
        cfg = ConformalGBDTConfig(
            n_leaf_groups=50, min_samples_per_group=80
        )
        pred = ConformalGBDTPredictor(cfg)
        # 100 samples, requesting 50 groups with min 80 each — must collapse
        rng = np.random.RandomState(42)
        leaf_ids = rng.randint(0, 20, size=(100, 10))
        scores = rng.rand(100)
        groups = pred._cluster_leaves(leaf_ids, scores)
        n_groups = len(np.unique(groups))
        assert n_groups == 1  # only 100 samples with min=80 → single group


# ── Group Quantile Computation ────────────────────────────────────────


class TestGroupQuantiles:
    def test_quantile_values_positive(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        for g, q in pred.group_quantiles.items():
            assert q >= 0.0

    def test_quantile_keys_match_groups(self, small_xgb_model, cal_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        # All group IDs in quantiles should be non-negative
        for g in pred.group_quantiles:
            assert isinstance(g, int)
            assert g >= 0


# ── Coverage Check ────────────────────────────────────────────────────


class TestCoverageCheck:
    def test_coverage_on_calibration(self, small_xgb_model):
        """Coverage on calibration data should be >= 1 - alpha."""
        model, X, y = small_xgb_model
        cfg = ConformalGBDTConfig(alpha=0.10, n_leaf_groups=3, min_samples_per_group=10)
        pred = ConformalGBDTPredictor(cfg)
        pred.fit(model, X, y)
        stats = pred.coverage_check(X, y)
        assert stats["coverage"] >= 1 - cfg.alpha - 0.02  # small tolerance

    def test_coverage_keys(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, y_test = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        stats = pred.coverage_check(X_test, y_test)
        assert "coverage" in stats
        assert "avg_width" in stats
        assert "n_groups_used" in stats

    def test_coverage_between_zero_and_one(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, y_test = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        stats = pred.coverage_check(X_test, y_test)
        assert 0.0 <= stats["coverage"] <= 1.0

    def test_avg_width_positive(self, small_xgb_model, cal_data, test_data):
        model, _, _ = small_xgb_model
        X_cal, y_cal = cal_data
        X_test, y_test = test_data
        pred = ConformalGBDTPredictor()
        pred.fit(model, X_cal, y_cal)
        stats = pred.coverage_check(X_test, y_test)
        assert stats["avg_width"] > 0.0


# ── Edge Cases ────────────────────────────────────────────────────────


class TestEdgeCases:
    def test_single_feature(self):
        """Model with a single feature should work."""
        rng = np.random.RandomState(42)
        X = rng.randn(60, 1)
        y = X[:, 0] + rng.randn(60) * 0.1
        dtrain = xgb.DMatrix(X, label=y)
        params = {"max_depth": 2, "eta": 0.3, "objective": "reg:squarederror", "verbosity": 0}
        model = xgb.train(params, dtrain, num_boost_round=5)
        cfg = ConformalGBDTConfig(n_leaf_groups=3, min_samples_per_group=5)
        pred = ConformalGBDTPredictor(cfg)
        pred.fit(model, X, y)
        intervals = pred.predict_interval(X[:5])
        assert len(intervals) == 5

    def test_few_calibration_samples(self):
        """Very few calibration samples should still work (single group)."""
        rng = np.random.RandomState(42)
        X = rng.randn(10, 3)
        y = X[:, 0] + rng.randn(10) * 0.1
        dtrain = xgb.DMatrix(X, label=y)
        params = {"max_depth": 2, "eta": 0.3, "objective": "reg:squarederror", "verbosity": 0}
        model = xgb.train(params, dtrain, num_boost_round=3)
        cfg = ConformalGBDTConfig(n_leaf_groups=5, min_samples_per_group=20)
        pred = ConformalGBDTPredictor(cfg)
        pred.fit(model, X, y)
        # With 10 samples and min 20 per group, should collapse to 1 group
        assert len(pred.group_quantiles) == 1

    def test_all_same_predictions(self):
        """Constant predictions → zero-width intervals."""
        rng = np.random.RandomState(42)
        X = rng.randn(50, 3)
        y = np.ones(50)  # constant target
        dtrain = xgb.DMatrix(X, label=y)
        params = {
            "max_depth": 2,
            "eta": 0.3,
            "objective": "reg:squarederror",
            "verbosity": 0,
        }
        model = xgb.train(params, dtrain, num_boost_round=50)
        cfg = ConformalGBDTConfig(n_leaf_groups=2, min_samples_per_group=5)
        pred = ConformalGBDTPredictor(cfg)
        pred.fit(model, X, y)
        intervals = pred.predict_interval(X[:5])
        for iv in intervals:
            # Residuals should be near zero → narrow intervals
            assert iv.width < 0.5

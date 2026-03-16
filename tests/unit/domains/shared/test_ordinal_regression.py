"""Tests for proportional odds ordinal regression with SOS adjustment."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.domains.shared.ordinal_regression import (
    OrdinalPrediction,
    OrdinalRegressionConfig,
    OrdinalRegressionModel,
)

# -------------------------------------------------------------------
# Config
# -------------------------------------------------------------------


class TestConfig:
    def test_defaults(self):
        cfg = OrdinalRegressionConfig()
        assert cfg.categories == ("loss", "push", "win")
        assert cfg.sos_weight == 0.3
        assert cfg.regularization == 0.01
        assert cfg.max_iter == 200
        assert cfg.learning_rate == 0.01
        assert cfg.tol == 1e-5

    def test_custom(self):
        cfg = OrdinalRegressionConfig(
            categories=("low", "mid", "high"),
            sos_weight=0.5,
            regularization=0.1,
            max_iter=500,
            learning_rate=0.005,
            tol=1e-6,
        )
        assert cfg.categories == ("low", "mid", "high")
        assert cfg.sos_weight == 0.5
        assert cfg.max_iter == 500

    def test_frozen(self):
        cfg = OrdinalRegressionConfig()
        with pytest.raises(AttributeError):
            cfg.sos_weight = 0.9  # type: ignore[misc]


# -------------------------------------------------------------------
# OrdinalPrediction
# -------------------------------------------------------------------


class TestOrdinalPrediction:
    def test_creation(self):
        pred = OrdinalPrediction(
            category_probs={"loss": 0.3, "push": 0.2, "win": 0.5},
            predicted_category="win",
            cumulative_probs={"loss": 0.3, "push": 0.5, "win": 1.0},
            confidence=0.5,
        )
        assert pred.predicted_category == "win"
        assert pred.confidence == 0.5
        assert pytest.approx(sum(pred.category_probs.values()), abs=1e-6) == 1.0

    def test_mutable(self):
        pred = OrdinalPrediction(
            category_probs={"a": 1.0},
            predicted_category="a",
            cumulative_probs={"a": 1.0},
            confidence=1.0,
        )
        pred.confidence = 0.8
        assert pred.confidence == 0.8


# -------------------------------------------------------------------
# Fit
# -------------------------------------------------------------------


class TestFit:
    def test_simple_3class(self):
        """Three clearly separated classes should be learnable."""
        rng = np.random.RandomState(42)
        n = 150
        X = np.concatenate(
            [
                rng.normal(-2, 0.5, (n, 1)),
                rng.normal(0, 0.5, (n, 1)),
                rng.normal(2, 0.5, (n, 1)),
            ]
        )
        y = np.array([0] * n + [1] * n + [2] * n)

        model = OrdinalRegressionModel()
        result = model.fit(X, y)
        assert result is model
        assert model._fitted is True

    def test_2class(self):
        """Binary case: K=2 categories should work fine."""
        rng = np.random.RandomState(123)
        n = 100
        X = np.concatenate(
            [
                rng.normal(-1, 0.5, (n, 1)),
                rng.normal(1, 0.5, (n, 1)),
            ]
        )
        y = np.array([0] * n + [1] * n)

        cfg = OrdinalRegressionConfig(categories=("no", "yes"))
        model = OrdinalRegressionModel(config=cfg)
        model.fit(X, y)
        assert model._fitted

    def test_convergence(self):
        """Loss should decrease over iterations."""
        rng = np.random.RandomState(7)
        n = 60
        X = np.concatenate(
            [
                rng.normal(-1, 0.3, (n, 2)),
                rng.normal(0, 0.3, (n, 2)),
                rng.normal(1, 0.3, (n, 2)),
            ]
        )
        y = np.array([0] * n + [1] * n + [2] * n)

        model = OrdinalRegressionModel()
        # Manually check loss decreases after a few steps
        model.config = OrdinalRegressionConfig(max_iter=1)
        model.fit(X, y)
        loss_early = model._compute_loss(X, y)

        model2 = OrdinalRegressionModel(config=OrdinalRegressionConfig(max_iter=200))
        model2.fit(X, y)
        loss_late = model2._compute_loss(X, y)
        assert loss_late <= loss_early

    def test_returns_self(self):
        rng = np.random.RandomState(0)
        X = rng.randn(30, 2)
        y = np.array([0] * 10 + [1] * 10 + [2] * 10)
        model = OrdinalRegressionModel()
        assert model.fit(X, y) is model


# -------------------------------------------------------------------
# Predict
# -------------------------------------------------------------------


class TestPredict:
    @pytest.fixture()
    def fitted_model(self):
        rng = np.random.RandomState(42)
        n = 100
        X = np.concatenate(
            [
                rng.normal(-2, 0.5, (n, 1)),
                rng.normal(0, 0.5, (n, 1)),
                rng.normal(2, 0.5, (n, 1)),
            ]
        )
        y = np.array([0] * n + [1] * n + [2] * n)
        model = OrdinalRegressionModel()
        model.fit(X, y)
        return model, X

    def test_basic_predict(self, fitted_model):
        model, X = fitted_model
        preds = model.predict(X[:5])
        assert len(preds) == 5
        for p in preds:
            assert isinstance(p, OrdinalPrediction)
            assert pytest.approx(sum(p.category_probs.values()), abs=1e-6) == 1.0

    def test_with_sos(self, fitted_model):
        model, X = fitted_model
        sos = np.ones(5) * 0.5
        preds = model.predict(X[:5], sos=sos)
        assert len(preds) == 5
        for p in preds:
            assert pytest.approx(sum(p.category_probs.values()), abs=1e-6) == 1.0

    def test_single_sample(self, fitted_model):
        model, X = fitted_model
        preds = model.predict(X[:1])
        assert len(preds) == 1


# -------------------------------------------------------------------
# PredictOne
# -------------------------------------------------------------------


class TestPredictOne:
    def test_predict_one(self):
        rng = np.random.RandomState(42)
        n = 80
        X = np.concatenate(
            [
                rng.normal(-2, 0.5, (n, 1)),
                rng.normal(0, 0.5, (n, 1)),
                rng.normal(2, 0.5, (n, 1)),
            ]
        )
        y = np.array([0] * n + [1] * n + [2] * n)
        model = OrdinalRegressionModel()
        model.fit(X, y)

        pred = model.predict_one(np.array([-2.0]))
        assert isinstance(pred, OrdinalPrediction)
        assert pred.predicted_category in ("loss", "push", "win")
        assert pytest.approx(sum(pred.category_probs.values()), abs=1e-6) == 1.0

    def test_predict_one_with_sos(self):
        rng = np.random.RandomState(42)
        n = 60
        X = np.concatenate(
            [
                rng.normal(-1, 0.3, (n, 1)),
                rng.normal(0, 0.3, (n, 1)),
                rng.normal(1, 0.3, (n, 1)),
            ]
        )
        y = np.array([0] * n + [1] * n + [2] * n)
        model = OrdinalRegressionModel()
        model.fit(X, y)

        pred = model.predict_one(np.array([1.0]), sos_value=0.5)
        assert isinstance(pred, OrdinalPrediction)


# -------------------------------------------------------------------
# Sigmoid
# -------------------------------------------------------------------


class TestSigmoid:
    def test_zero(self):
        model = OrdinalRegressionModel()
        assert model._sigmoid(0.0) == pytest.approx(0.5)

    def test_large_positive(self):
        model = OrdinalRegressionModel()
        assert model._sigmoid(500.0) == pytest.approx(1.0, abs=1e-6)

    def test_large_negative(self):
        model = OrdinalRegressionModel()
        assert model._sigmoid(-500.0) == pytest.approx(0.0, abs=1e-6)


# -------------------------------------------------------------------
# Cumulative Probs
# -------------------------------------------------------------------


class TestCumulativeProbs:
    def test_monotonically_increasing(self):
        rng = np.random.RandomState(42)
        n = 60
        X = np.concatenate(
            [
                rng.normal(-1, 0.3, (n, 1)),
                rng.normal(0, 0.3, (n, 1)),
                rng.normal(1, 0.3, (n, 1)),
            ]
        )
        y = np.array([0] * n + [1] * n + [2] * n)
        model = OrdinalRegressionModel()
        model.fit(X, y)

        x = np.array([0.5])
        cum = model._cumulative_probs(x)
        # Cumulative probs should be non-decreasing
        for i in range(1, len(cum)):
            assert cum[i] >= cum[i - 1] - 1e-10

    def test_in_unit_interval(self):
        rng = np.random.RandomState(42)
        X = rng.randn(60, 2)
        y = np.array([0] * 20 + [1] * 20 + [2] * 20)
        model = OrdinalRegressionModel()
        model.fit(X, y)

        x = np.array([0.0, 0.0])
        cum = model._cumulative_probs(x)
        for c in cum:
            assert 0.0 <= c <= 1.0


# -------------------------------------------------------------------
# Category Probs
# -------------------------------------------------------------------


class TestCategoryProbs:
    def test_sum_to_one(self):
        rng = np.random.RandomState(42)
        X = rng.randn(90, 2)
        y = np.array([0] * 30 + [1] * 30 + [2] * 30)
        model = OrdinalRegressionModel()
        model.fit(X, y)

        x = np.array([0.5, -0.3])
        cum = model._cumulative_probs(x)
        cat = model._category_probs_from_cumulative(cum)
        assert pytest.approx(cat.sum(), abs=1e-6) == 1.0

    def test_non_negative(self):
        rng = np.random.RandomState(42)
        X = rng.randn(90, 2)
        y = np.array([0] * 30 + [1] * 30 + [2] * 30)
        model = OrdinalRegressionModel()
        model.fit(X, y)

        x = np.array([0.5, -0.3])
        cum = model._cumulative_probs(x)
        cat = model._category_probs_from_cumulative(cum)
        assert np.all(cat >= 0.0)


# -------------------------------------------------------------------
# Edge Cases
# -------------------------------------------------------------------


class TestEdgeCases:
    def test_unfitted_predict_raises(self):
        model = OrdinalRegressionModel()
        with pytest.raises(RuntimeError, match="not been fitted"):
            model.predict(np.array([[1.0, 2.0]]))

    def test_unfitted_predict_one_raises(self):
        model = OrdinalRegressionModel()
        with pytest.raises(RuntimeError, match="not been fitted"):
            model.predict_one(np.array([1.0]))

    def test_single_feature(self):
        rng = np.random.RandomState(42)
        X = rng.randn(60, 1)
        y = np.array([0] * 20 + [1] * 20 + [2] * 20)
        model = OrdinalRegressionModel()
        model.fit(X, y)
        preds = model.predict(X[:3])
        assert len(preds) == 3

    def test_mismatched_dims(self):
        model = OrdinalRegressionModel()
        X = np.array([[1.0, 2.0], [3.0, 4.0]])
        y = np.array([0, 1, 2])  # 3 labels for 2 samples
        with pytest.raises(ValueError, match="samples"):
            model.fit(X, y)

    def test_sos_mismatched_dims(self):
        model = OrdinalRegressionModel()
        X = np.array([[1.0], [2.0], [3.0]])
        y = np.array([0, 1, 2])
        sos = np.array([0.1, 0.2])  # 2 entries for 3 samples
        with pytest.raises(ValueError, match="SOS"):
            model.fit(X, y, sos=sos)

    def test_labels_out_of_range(self):
        model = OrdinalRegressionModel()
        X = np.array([[1.0], [2.0], [3.0]])
        y = np.array([0, 1, 5])  # 5 is out of range for 3 categories
        with pytest.raises(ValueError, match="Labels"):
            model.fit(X, y)

    def test_predict_confidence_bounded(self):
        rng = np.random.RandomState(42)
        X = rng.randn(90, 2)
        y = np.array([0] * 30 + [1] * 30 + [2] * 30)
        model = OrdinalRegressionModel()
        model.fit(X, y)
        preds = model.predict(X)
        for p in preds:
            assert 0.0 <= p.confidence <= 1.0

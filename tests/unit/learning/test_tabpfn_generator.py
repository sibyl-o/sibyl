"""Tests for TabPFNFeatureGenerator — TabPFN meta-feature generation with k-NN fallback."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from sibyl.learning.tabpfn_generator import (
    TabPFNFeatureGenerator,
    TabPFNFeatureResult,
    TabPFNGeneratorConfig,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_data(
    n: int = 50,
    d: int = 10,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Generate binary classification data."""
    rng = np.random.default_rng(seed)
    X = rng.standard_normal((n, d))
    y = (X[:, 0] > 0).astype(float)
    return X, y


# ===========================================================================
# Config
# ===========================================================================


class TestConfig:
    def test_defaults(self):
        cfg = TabPFNGeneratorConfig()
        assert cfg.n_ensemble == 5
        assert cfg.output_type == "prob"
        assert cfg.feature_prefix == "tabpfn_"
        assert cfg.max_features == 100
        assert cfg.max_samples == 1024

    def test_custom_values(self):
        cfg = TabPFNGeneratorConfig(
            n_ensemble=10,
            output_type="both",
            feature_prefix="meta_",
            max_features=50,
            max_samples=512,
        )
        assert cfg.n_ensemble == 10
        assert cfg.output_type == "both"
        assert cfg.feature_prefix == "meta_"

    def test_frozen(self):
        cfg = TabPFNGeneratorConfig()
        with pytest.raises(AttributeError):
            cfg.n_ensemble = 99  # type: ignore[misc]


# ===========================================================================
# Result
# ===========================================================================


class TestResult:
    def test_result_creation(self):
        features = np.ones((3, 2))
        result = TabPFNFeatureResult(
            features=features,
            feature_names=["a", "b"],
            n_features_generated=2,
            tabpfn_available=False,
        )
        assert result.n_features_generated == 2
        assert result.tabpfn_available is False
        assert result.feature_names == ["a", "b"]
        np.testing.assert_array_equal(result.features, features)

    def test_result_mutable(self):
        result = TabPFNFeatureResult(
            features=np.zeros((1, 1)),
            feature_names=["x"],
            n_features_generated=1,
            tabpfn_available=False,
        )
        result.tabpfn_available = True
        assert result.tabpfn_available is True


# ===========================================================================
# Fit
# ===========================================================================


class TestFit:
    def test_basic_fit(self):
        X, y = _make_data(30, 5)
        gen = TabPFNFeatureGenerator()
        result = gen.fit(X, y)
        assert result is gen  # returns self
        assert gen._fitted is True
        assert gen._train_X is not None
        assert gen._train_y is not None

    def test_fit_subsamples_when_exceeds_max(self):
        X, y = _make_data(200, 5)
        cfg = TabPFNGeneratorConfig(max_samples=50)
        gen = TabPFNFeatureGenerator(cfg)
        gen.fit(X, y)
        assert gen._train_X is not None
        assert len(gen._train_X) <= 50

    def test_fit_empty_raises(self):
        gen = TabPFNFeatureGenerator()
        with pytest.raises(ValueError, match="empty"):
            gen.fit(np.empty((0, 5)), np.empty(0))

    def test_fit_truncates_features(self):
        X, y = _make_data(20, 150)
        cfg = TabPFNGeneratorConfig(max_features=100)
        gen = TabPFNFeatureGenerator(cfg)
        gen.fit(X, y)
        assert gen._train_X is not None
        assert gen._train_X.shape[1] == 100

    def test_fit_mismatched_lengths_raises(self):
        gen = TabPFNFeatureGenerator()
        with pytest.raises(ValueError, match="mismatch"):
            gen.fit(np.ones((10, 3)), np.ones(5))


# ===========================================================================
# Transform (k-NN fallback — tabpfn not installed)
# ===========================================================================


class TestTransform:
    def test_fallback_shape(self):
        X, y = _make_data(30, 5)
        gen = TabPFNFeatureGenerator()
        gen.fit(X, y)
        meta = gen.transform(X)
        assert meta.shape == (30, 4)  # 4 kNN features

    def test_fallback_correct_feature_count(self):
        X, y = _make_data(40, 8)
        gen = TabPFNFeatureGenerator()
        gen.fit(X, y)
        meta = gen.transform(X)
        names = gen.get_feature_names()
        assert meta.shape[1] == len(names)

    def test_unfitted_raises(self):
        gen = TabPFNFeatureGenerator()
        with pytest.raises(RuntimeError, match="not been fitted"):
            gen.transform(np.ones((5, 3)))


# ===========================================================================
# FitTransform
# ===========================================================================


class TestFitTransform:
    def test_fit_transform(self):
        X, y = _make_data(30, 5)
        gen = TabPFNFeatureGenerator()
        meta = gen.fit_transform(X, y)
        assert meta.shape[0] == 30
        assert gen._fitted is True


# ===========================================================================
# GetFeatureNames
# ===========================================================================


class TestGetFeatureNames:
    def test_fallback_prefix(self):
        gen = TabPFNFeatureGenerator()
        gen.fit(*_make_data(20, 3))
        names = gen.get_feature_names()
        assert all(n.startswith("tabpfn_") for n in names)

    def test_fallback_count(self):
        gen = TabPFNFeatureGenerator()
        gen.fit(*_make_data(20, 3))
        names = gen.get_feature_names()
        assert len(names) == 4  # kNN fallback always returns 4

    def test_custom_prefix(self):
        cfg = TabPFNGeneratorConfig(feature_prefix="meta_")
        gen = TabPFNFeatureGenerator(cfg)
        gen.fit(*_make_data(20, 3))
        names = gen.get_feature_names()
        assert all(n.startswith("meta_") for n in names)

    @patch.dict("sys.modules", {"tabpfn": MagicMock()})
    def test_tabpfn_prob_names(self):
        cfg = TabPFNGeneratorConfig(output_type="prob")
        gen = TabPFNFeatureGenerator(cfg)
        gen._tabpfn_available = True  # force
        names = gen.get_feature_names()
        assert names == ["tabpfn_prob_mean", "tabpfn_prob_std"]

    @patch.dict("sys.modules", {"tabpfn": MagicMock()})
    def test_tabpfn_logit_names(self):
        cfg = TabPFNGeneratorConfig(output_type="logit")
        gen = TabPFNFeatureGenerator(cfg)
        gen._tabpfn_available = True
        names = gen.get_feature_names()
        assert names == ["tabpfn_logit_mean", "tabpfn_logit_std"]

    @patch.dict("sys.modules", {"tabpfn": MagicMock()})
    def test_tabpfn_both_names(self):
        cfg = TabPFNGeneratorConfig(output_type="both")
        gen = TabPFNFeatureGenerator(cfg)
        gen._tabpfn_available = True
        names = gen.get_feature_names()
        assert len(names) == 4
        assert "tabpfn_prob_mean" in names
        assert "tabpfn_logit_std" in names


# ===========================================================================
# k-NN Fallback
# ===========================================================================


class TestKNNFallback:
    def test_reasonable_distances(self):
        X, y = _make_data(30, 5)
        gen = TabPFNFeatureGenerator()
        gen.fit(X, y)
        meta = gen._knn_fallback(X)
        # Distances should be non-negative
        assert (meta[:, 0] >= 0).all()  # dist_pos
        assert (meta[:, 1] >= 0).all()  # dist_neg
        assert (meta[:, 2] >= 0).all()  # ratio

    def test_frac_pos_in_range(self):
        X, y = _make_data(30, 5)
        gen = TabPFNFeatureGenerator()
        gen.fit(X, y)
        meta = gen._knn_fallback(X)
        # Fraction of positive neighbours must be in [0, 1]
        assert (meta[:, 3] >= 0).all()
        assert (meta[:, 3] <= 1).all()

    def test_correct_shape(self):
        X, y = _make_data(20, 4)
        gen = TabPFNFeatureGenerator()
        gen.fit(X, y)
        meta = gen._knn_fallback(X[:5])
        assert meta.shape == (5, 4)


# ===========================================================================
# Subsample
# ===========================================================================


class TestSubsample:
    def test_correct_size(self):
        X, y = _make_data(200, 3)
        cfg = TabPFNGeneratorConfig(max_samples=50)
        gen = TabPFNFeatureGenerator(cfg)
        Xs, ys = gen._subsample(X, y)
        assert len(Xs) <= 50
        assert len(ys) <= 50

    def test_preserves_labels(self):
        X, y = _make_data(200, 3)
        cfg = TabPFNGeneratorConfig(max_samples=80)
        gen = TabPFNFeatureGenerator(cfg)
        Xs, ys = gen._subsample(X, y)
        # Both classes should be present
        assert 0.0 in ys
        assert 1.0 in ys

    def test_no_op_when_small(self):
        X, y = _make_data(10, 3)
        cfg = TabPFNGeneratorConfig(max_samples=1024)
        gen = TabPFNFeatureGenerator(cfg)
        Xs, ys = gen._subsample(X, y)
        assert len(Xs) == 10


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_unfitted_transform_raises(self):
        gen = TabPFNFeatureGenerator()
        with pytest.raises(RuntimeError, match="not been fitted"):
            gen.transform(np.ones((3, 2)))

    def test_single_sample_transform(self):
        X, y = _make_data(20, 3)
        gen = TabPFNFeatureGenerator()
        gen.fit(X, y)
        meta = gen.transform(X[:1])
        assert meta.shape == (1, 4)

    def test_invalid_output_type(self):
        with pytest.raises(ValueError, match="output_type"):
            TabPFNFeatureGenerator(TabPFNGeneratorConfig(output_type="invalid"))

    def test_1d_input_raises(self):
        gen = TabPFNFeatureGenerator()
        with pytest.raises(ValueError, match="2-D"):
            gen.fit(np.ones(10), np.ones(10))

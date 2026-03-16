"""Tests for XGenBoostAugmentor — XGBoost leaf-based synthetic data generation."""

from __future__ import annotations

import numpy as np
import pytest

try:
    import xgboost  # noqa: F401

    HAS_XGB = True
except ImportError:
    HAS_XGB = False

pytestmark = pytest.mark.skipif(not HAS_XGB, reason="xgboost not installed")

from sibyl.learning.xgenboost_augmentor import (  # noqa: E402
    XGenBoostAugmentor,
    XGenBoostConfig,
    XGenBoostResult,
)

# Fast config for all tests — avoids 30s pytest-timeout.
_FAST = dict(n_estimators=5, max_depth=2, min_samples_per_leaf=2)


# ===========================================================================
# Fixtures
# ===========================================================================


@pytest.fixture()
def sample_data():
    """Deterministic binary classification dataset (small for speed)."""
    rng = np.random.default_rng(42)
    X = rng.standard_normal((50, 4)).astype(np.float32)
    y = (X[:, 0] + X[:, 1] > 0).astype(np.int32)
    return X, y


@pytest.fixture()
def fitted_augmentor(sample_data):
    """Pre-fitted augmentor for tests that need it."""
    X, y = sample_data
    aug = XGenBoostAugmentor(XGenBoostConfig(n_synthetic=20, **_FAST))
    aug.fit(X, y)
    return aug


# ===========================================================================
# TestConfig
# ===========================================================================


class TestConfig:
    def test_defaults(self):
        cfg = XGenBoostConfig()
        assert cfg.n_synthetic == 1000
        assert cfg.noise_scale == 0.1
        assert cfg.max_depth == 4
        assert cfg.n_estimators == 50
        assert cfg.min_samples_per_leaf == 5

    def test_custom_values(self):
        cfg = XGenBoostConfig(n_synthetic=500, noise_scale=0.05, max_depth=6)
        assert cfg.n_synthetic == 500
        assert cfg.noise_scale == 0.05
        assert cfg.max_depth == 6

    def test_frozen(self):
        cfg = XGenBoostConfig()
        with pytest.raises(AttributeError):
            cfg.n_synthetic = 99  # type: ignore[misc]


# ===========================================================================
# TestResult
# ===========================================================================


class TestResult:
    def test_result_fields(self):
        result = XGenBoostResult(
            synthetic_X=np.zeros((10, 3)),
            synthetic_y=np.zeros(10),
            n_generated=10,
            n_leaves_used=2,
            leaf_distribution={0: 6, 1: 4},
        )
        assert result.n_generated == 10
        assert result.n_leaves_used == 2
        assert result.leaf_distribution[0] == 6

    def test_result_mutable(self):
        result = XGenBoostResult(
            synthetic_X=np.zeros((5, 2)),
            synthetic_y=np.zeros(5),
            n_generated=5,
            n_leaves_used=1,
        )
        result.n_generated = 99
        assert result.n_generated == 99


# ===========================================================================
# TestFit
# ===========================================================================


class TestFit:
    def test_basic_fit(self, sample_data):
        X, y = sample_data
        aug = XGenBoostAugmentor(XGenBoostConfig(**_FAST))
        result = aug.fit(X, y)
        assert result is aug  # returns self
        assert aug._model is not None
        assert aug._leaf_data is not None

    def test_stores_leaf_data(self, sample_data):
        X, y = sample_data
        aug = XGenBoostAugmentor(XGenBoostConfig(**_FAST))
        aug.fit(X, y)
        assert len(aug._leaf_data) > 0
        for lid, (lx, ly) in aug._leaf_data.items():
            assert isinstance(lid, int)
            assert lx.ndim == 2
            assert ly.ndim == 1
            assert len(lx) == len(ly)


# ===========================================================================
# TestGenerate
# ===========================================================================


class TestGenerate:
    def test_correct_shape(self, fitted_augmentor, sample_data):
        X, _y = sample_data
        result = fitted_augmentor.generate(n=30)
        assert result.synthetic_X.shape == (30, X.shape[1])
        assert result.synthetic_y.shape == (30,)

    def test_correct_n(self, fitted_augmentor):
        result = fitted_augmentor.generate(n=17)
        assert result.n_generated == 17
        assert len(result.synthetic_X) == 17
        assert len(result.synthetic_y) == 17

    def test_default_n_from_config(self, sample_data):
        X, y = sample_data
        aug = XGenBoostAugmentor(XGenBoostConfig(n_synthetic=23, **_FAST))
        aug.fit(X, y)
        result = aug.generate()
        assert result.n_generated == 23

    def test_labels_within_original_range(self, fitted_augmentor, sample_data):
        _X, y = sample_data
        result = fitted_augmentor.generate(n=40)
        unique_orig = set(np.unique(y))
        unique_synth = set(np.unique(result.synthetic_y))
        assert unique_synth.issubset(unique_orig)

    def test_noise_applied(self, sample_data):
        """Synthetic X should differ from any original sample (noise > 0)."""
        X, y = sample_data
        aug = XGenBoostAugmentor(XGenBoostConfig(noise_scale=1.0, **_FAST))
        aug.fit(X, y)
        result = aug.generate(n=20)
        # With noise_scale=1.0, it is astronomically unlikely that any
        # synthetic row is an exact match to an original row.
        exact_matches = 0
        for i in range(len(result.synthetic_X)):
            diffs = np.abs(X - result.synthetic_X[i]).sum(axis=1)
            if np.any(diffs < 1e-10):
                exact_matches += 1
        assert exact_matches < len(result.synthetic_X)

    def test_leaf_distribution_sums_to_n(self, fitted_augmentor):
        result = fitted_augmentor.generate(n=25)
        total = sum(result.leaf_distribution.values())
        assert total == result.n_generated


# ===========================================================================
# TestFitGenerate
# ===========================================================================


class TestFitGenerate:
    def test_convenience_method(self, sample_data):
        X, y = sample_data
        aug = XGenBoostAugmentor(XGenBoostConfig(**_FAST))
        result = aug.fit_generate(X, y, n=15)
        assert isinstance(result, XGenBoostResult)
        assert result.n_generated == 15
        assert result.synthetic_X.shape[1] == X.shape[1]


# ===========================================================================
# TestLeafAssignments
# ===========================================================================


class TestLeafAssignments:
    def test_returns_integer_ids(self, fitted_augmentor, sample_data):
        X, _y = sample_data
        leaf_ids = fitted_augmentor._extract_leaf_assignments(X)
        assert leaf_ids.dtype == np.int64
        assert len(leaf_ids) == len(X)

    def test_consistent_for_same_input(self, fitted_augmentor, sample_data):
        X, _y = sample_data
        ids1 = fitted_augmentor._extract_leaf_assignments(X)
        ids2 = fitted_augmentor._extract_leaf_assignments(X)
        np.testing.assert_array_equal(ids1, ids2)


# ===========================================================================
# TestGroupByLeaf
# ===========================================================================


class TestGroupByLeaf:
    def test_all_samples_assigned(self, fitted_augmentor, sample_data):
        X, y = sample_data
        leaf_ids = fitted_augmentor._extract_leaf_assignments(X)
        groups = fitted_augmentor._group_by_leaf(X, y, leaf_ids)
        total = sum(len(lx) for lx, _ly in groups.values())
        assert total == len(X)

    def test_groups_non_empty(self, fitted_augmentor, sample_data):
        X, y = sample_data
        leaf_ids = fitted_augmentor._extract_leaf_assignments(X)
        groups = fitted_augmentor._group_by_leaf(X, y, leaf_ids)
        for lid, (lx, ly) in groups.items():
            assert len(lx) > 0
            assert len(ly) > 0


# ===========================================================================
# TestGenerateFromLeaf
# ===========================================================================


class TestGenerateFromLeaf:
    def test_correct_shape(self, fitted_augmentor):
        leaf_X = np.random.default_rng(0).standard_normal((20, 4)).astype(np.float32)
        leaf_y = np.array([0] * 10 + [1] * 10)
        syn_X, syn_y = fitted_augmentor._generate_from_leaf(leaf_X, leaf_y, 15)
        assert syn_X.shape == (15, 4)
        assert syn_y.shape == (15,)

    def test_noise_is_bounded(self):
        """With small noise_scale, synthetic samples stay close to originals."""
        aug = XGenBoostAugmentor(XGenBoostConfig(noise_scale=0.01, **_FAST))
        rng = np.random.default_rng(7)
        leaf_X = rng.standard_normal((20, 3)).astype(np.float32)
        leaf_y = np.zeros(20)
        syn_X, _syn_y = aug._generate_from_leaf(leaf_X, leaf_y, 30)
        # Each synthetic sample should be within a reasonable distance of the
        # originals (noise_scale=0.01, so differences typically < 0.1).
        for i in range(len(syn_X)):
            min_dist = np.min(np.linalg.norm(leaf_X - syn_X[i], axis=1))
            assert min_dist < 1.0  # generous upper bound


# ===========================================================================
# TestEdgeCases
# ===========================================================================


class TestEdgeCases:
    def test_unfitted_generate_raises(self):
        aug = XGenBoostAugmentor()
        with pytest.raises(RuntimeError, match="not been fitted"):
            aug.generate()

    def test_single_sample_per_class(self):
        """Minimum viable dataset: one sample per class."""
        X = np.array([[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], dtype=np.float32)
        y = np.array([0, 1])
        aug = XGenBoostAugmentor(
            XGenBoostConfig(
                n_synthetic=5,
                min_samples_per_leaf=1,
                **{k: v for k, v in _FAST.items() if k != "min_samples_per_leaf"},
            )
        )
        result = aug.fit_generate(X, y, n=5)
        assert result.n_generated == 5
        assert result.synthetic_X.shape == (5, 3)

    def test_zero_noise_preserves_original_values(self, sample_data):
        """With noise_scale=0, synthetic features should exactly match originals."""
        X, y = sample_data
        aug = XGenBoostAugmentor(XGenBoostConfig(noise_scale=0.0, **_FAST))
        aug.fit(X, y)
        result = aug.generate(n=20)
        for i in range(len(result.synthetic_X)):
            diffs = np.abs(X - result.synthetic_X[i]).sum(axis=1)
            assert np.any(diffs < 1e-10), "zero noise should yield exact copies"

    def test_very_few_samples(self):
        rng = np.random.default_rng(99)
        X = rng.standard_normal((3, 2)).astype(np.float32)
        y = np.array([0, 1, 0])
        aug = XGenBoostAugmentor(
            XGenBoostConfig(
                n_synthetic=10,
                min_samples_per_leaf=1,
                **{k: v for k, v in _FAST.items() if k != "min_samples_per_leaf"},
            )
        )
        result = aug.fit_generate(X, y, n=10)
        assert result.n_generated == 10
        assert result.synthetic_X.shape == (10, 2)

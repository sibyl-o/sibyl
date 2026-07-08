"""Tests for PCA drift detection in FeatureHealthChecker."""

from __future__ import annotations

import numpy as np

from sibyl.learning.feature_drift import PCADriftDetector
from sibyl.risk.feature_health import FeatureHealthChecker, HealthConfig


def _make_detector(n_features: int = 5, n_samples: int = 100):
    """Create a fitted PCADriftDetector on random normal data."""
    rng = np.random.RandomState(42)
    X_train = rng.randn(n_samples, n_features)
    detector = PCADriftDetector(n_components=0.95, threshold_k=3.0)
    detector.fit(X_train)
    return detector


FEATURE_NAMES = [f"f{i}" for i in range(5)]


class TestNoPCADetector:
    def test_none_detector_no_change(self):
        checker = FeatureHealthChecker(pca_detector=None)
        features = {f"f{i}": float(i) for i in range(10)}
        result = checker.check_features(features)
        assert result.pca_drift_detected is False

    def test_backward_compatible(self):
        checker = FeatureHealthChecker()
        result = checker.check_features({"a": 1.0, "b": 2.0})
        assert result.pca_drift_detected is False


class TestPCAInDistribution:
    def test_normal_features_no_drift(self):
        detector = _make_detector()
        rng = np.random.RandomState(99)
        features = {f"f{i}": float(rng.randn()) for i in range(5)}
        checker = FeatureHealthChecker(
            pca_detector=detector,
            pca_feature_names=FEATURE_NAMES,
        )
        result = checker.check_features(features)
        assert result.pca_drift_detected is False


class TestPCAOutOfDistribution:
    def test_extreme_features_drift_detected(self):
        detector = _make_detector()
        features = {f"f{i}": 1000.0 for i in range(5)}
        checker = FeatureHealthChecker(
            pca_detector=detector,
            pca_feature_names=FEATURE_NAMES,
        )
        result = checker.check_features(features)
        assert result.pca_drift_detected is True
        assert any("PCA feature drift" in issue for issue in result.issues)

    def test_drift_does_not_block_trades(self):
        """PCA drift is a warning, not a hard block."""
        detector = _make_detector()
        features = {f"f{i}": 1000.0 for i in range(5)}
        checker = FeatureHealthChecker(
            config=HealthConfig(block_on_critical=False, block_on_low_count=False),
            pca_detector=detector,
            pca_feature_names=FEATURE_NAMES,
        )
        result = checker.check_features(features)
        assert result.pca_drift_detected is True
        # PCA drift alone should not make the result unhealthy
        assert result.healthy is True


class TestPCAFeatureOrdering:
    def test_features_converted_correctly(self):
        detector = _make_detector(n_features=3)
        names = ["a", "b", "c"]
        features = {"a": 0.1, "b": 0.2, "c": 0.3}
        checker = FeatureHealthChecker(
            pca_detector=detector,
            pca_feature_names=names,
        )
        result = checker.check_features(features)
        # In distribution, should not drift
        assert result.pca_drift_detected is False

    def test_missing_features_default_to_zero(self):
        detector = _make_detector(n_features=3)
        names = ["a", "b", "c"]
        features = {"a": 0.1}  # b, c missing → default to 0.0
        checker = FeatureHealthChecker(
            pca_detector=detector,
            pca_feature_names=names,
        )
        result = checker.check_features(features)
        assert isinstance(result.pca_drift_detected, bool)


class TestPCADriftNaNSanitized:
    def test_nan_feature_not_passed_to_detector(self):
        """A present-but-NaN drift feature is sanitized to 0.0, not propagated.

        ``features.get(f, 0.0)`` only defaults on a MISSING key; a key present
        with a NaN value would otherwise flow into the detector and produce a
        NaN drift score (NaN comparisons are always False → drift fails open).
        """
        seen: dict[str, np.ndarray] = {}

        class SpyDetector:
            def check(self, X):
                seen["X"] = X
                return None

        checker = FeatureHealthChecker(
            pca_detector=SpyDetector(),
            pca_feature_names=["a", "b", "c"],
        )
        checker.check_features({"a": 1.0, "b": float("nan"), "c": 2.0})
        assert "X" in seen
        assert np.isfinite(seen["X"]).all(), "NaN feature leaked into the drift detector"


class TestPCACheckFailsGracefully:
    def test_exception_in_detector_does_not_raise(self):
        """If PCA check fails, it should be silently ignored."""

        class BrokenDetector:
            def check(self, X):
                raise RuntimeError("boom")

        checker = FeatureHealthChecker(
            pca_detector=BrokenDetector(),
            pca_feature_names=["a", "b"],
        )
        # Should not raise
        result = checker.check_features({"a": 1.0, "b": 2.0})
        assert result.pca_drift_detected is False

    def test_empty_feature_names_skips_check(self):
        detector = _make_detector()
        checker = FeatureHealthChecker(
            pca_detector=detector,
            pca_feature_names=[],
        )
        result = checker.check_features({"a": 1.0})
        assert result.pca_drift_detected is False

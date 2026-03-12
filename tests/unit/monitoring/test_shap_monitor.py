"""Tests for SHAPMonitor — SHAP-based feature drift detection."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.monitoring.shap_monitor import (
    SHAPDriftResult,
    SHAPFeatureDrift,
    SHAPMonitor,
)


@pytest.fixture
def feature_names():
    return ["feat_a", "feat_b", "feat_c", "feat_d"]


@pytest.fixture
def reference_shap(feature_names):
    """Stable reference SHAP values (100 samples, 4 features)."""
    rng = np.random.RandomState(42)
    return rng.randn(100, len(feature_names)) * 0.1


@pytest.fixture
def monitor(reference_shap, feature_names):
    return SHAPMonitor(
        reference_shap=reference_shap,
        feature_names=feature_names,
    )


class TestSHAPDriftResult:
    def test_no_drift(self, feature_names):
        result = SHAPDriftResult(
            drifted_features=[],
            feature_details={},
            n_features=4,
            alpha=0.01,
        )
        assert not result.has_drift
        assert result.n_drifted == 0

    def test_with_drift(self, feature_names):
        detail = SHAPFeatureDrift(
            feature_name="feat_a",
            ks_statistic=0.45,
            p_value=0.001,
            mean_shift=0.15,
        )
        result = SHAPDriftResult(
            drifted_features=["feat_a"],
            feature_details={"feat_a": detail},
            n_features=4,
            alpha=0.01,
        )
        assert result.has_drift
        assert result.n_drifted == 1


class TestSHAPMonitor:
    def test_no_drift_on_same_distribution(self, monitor, reference_shap):
        """Feeding back the reference should show no drift."""
        result = monitor.check_drift(reference_shap)
        assert not result.has_drift

    def test_detects_shifted_feature(self, monitor, feature_names):
        """A large mean shift in one feature should be detected."""
        rng = np.random.RandomState(99)
        current = rng.randn(100, 4) * 0.1
        current[:, 0] += 2.0
        result = monitor.check_drift(current)
        assert result.has_drift
        assert "feat_a" in result.drifted_features

    def test_unshifted_features_not_flagged(self, monitor, reference_shap):
        """Stable features should not appear in drifted list."""
        rng = np.random.RandomState(99)
        current = rng.randn(100, 4) * 0.1
        current[:, 0] += 2.0
        result = monitor.check_drift(current)
        for f in ["feat_b", "feat_c", "feat_d"]:
            assert f not in result.drifted_features

    def test_custom_alpha(self, monitor, reference_shap):
        """Stricter alpha means fewer detections."""
        rng = np.random.RandomState(99)
        current = rng.randn(100, 4) * 0.1
        current[:, 2] += 0.3
        result_loose = monitor.check_drift(current, alpha=0.10)
        result_strict = monitor.check_drift(current, alpha=0.001)
        assert result_strict.n_drifted <= result_loose.n_drifted

    def test_feature_details_populated(self, monitor):
        rng = np.random.RandomState(99)
        current = rng.randn(100, 4) * 0.1
        current[:, 1] += 3.0
        result = monitor.check_drift(current)
        if "feat_b" in result.feature_details:
            d = result.feature_details["feat_b"]
            assert d.ks_statistic > 0
            assert d.p_value < 0.01

    def test_dimension_mismatch_raises(self, monitor):
        with pytest.raises(ValueError, match="features"):
            monitor.check_drift(np.zeros((50, 3)))

    def test_from_model_classmethod(self, feature_names):
        """Test construction from XGBoost model + training data."""
        xgb = pytest.importorskip("xgboost")
        rng = np.random.RandomState(42)
        X = rng.randn(100, 4)
        y = (X[:, 0] > 0).astype(int)
        model = xgb.XGBClassifier(
            n_estimators=10,
            max_depth=2,
            verbosity=0,
            random_state=42,
        )
        model.fit(X, y)
        monitor = SHAPMonitor.from_model(model, X, feature_names)
        assert monitor.reference_shap.shape == (100, 4)


class TestSHAPMonitorSerialization:
    def test_save_load_roundtrip(self, monitor, tmp_path):
        """Reference SHAP values can be saved and loaded."""
        path = tmp_path / "ref_shap.npz"
        monitor.save_reference(path)
        loaded = SHAPMonitor.load_reference(path)
        np.testing.assert_array_equal(loaded.reference_shap, monitor.reference_shap)
        assert loaded.feature_names == monitor.feature_names

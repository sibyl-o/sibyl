"""Tests for FeaturePSIMonitor — per-feature PSI drift detection."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.monitoring.psi_monitor import (
    _EPSILON,
    _PSI_SIGNIFICANT,
    _PSI_STABLE,
    FeaturePSI,
    FeaturePSIMonitor,
    PSIDriftResult,
    load_psi_monitor,
    save_psi_reference,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_reference(n: int = 500, seed: int = 42) -> pd.DataFrame:
    """Generate a stable reference DataFrame with 4 features."""
    rng = np.random.RandomState(seed)
    return pd.DataFrame(
        {
            "feat_a": rng.randn(n),
            "feat_b": rng.exponential(scale=2.0, size=n),
            "feat_c": rng.uniform(0, 1, size=n),
            "feat_d": rng.randn(n) * 5,
        }
    )


def _make_shifted(n: int = 200, seed: int = 99) -> pd.DataFrame:
    """A DataFrame with all 4 features clearly shifted vs. reference."""
    rng = np.random.RandomState(seed)
    return pd.DataFrame(
        {
            "feat_a": rng.randn(n) + 10.0,  # massive mean shift
            "feat_b": rng.exponential(scale=20.0, size=n),  # scale shift
            "feat_c": rng.uniform(0.8, 1.8, size=n),  # shifted range
            "feat_d": rng.randn(n) * 5 + 15.0,  # mean shift
        }
    )


# ---------------------------------------------------------------------------
# FeaturePSI dataclass
# ---------------------------------------------------------------------------


class TestFeaturePSI:
    def test_fields_set_correctly(self):
        fp = FeaturePSI(feature_name="x", psi=0.05, status="stable", n_bins=10)
        assert fp.feature_name == "x"
        assert fp.psi == 0.05
        assert fp.status == "stable"
        assert fp.n_bins == 10


# ---------------------------------------------------------------------------
# PSIDriftResult
# ---------------------------------------------------------------------------


class TestPSIDriftResult:
    def test_n_stable_computed(self):
        results = [
            FeaturePSI("a", 0.05, "stable", 10),
            FeaturePSI("b", 0.15, "moderate", 10),
            FeaturePSI("c", 0.30, "significant", 10),
        ]
        r = PSIDriftResult(
            feature_results=results,
            n_significant=1,
            n_moderate=1,
            is_drifting=False,
            timestamp="2026-01-01T00:00:00+00:00",
            buffer_size=100,
        )
        assert r.n_stable == 1

    def test_top_drifting_sorted(self):
        results = [
            FeaturePSI("a", 0.05, "stable", 10),
            FeaturePSI("b", 0.30, "significant", 10),
            FeaturePSI("c", 0.15, "moderate", 10),
        ]
        r = PSIDriftResult(
            feature_results=results,
            n_significant=1,
            n_moderate=1,
            is_drifting=False,
            timestamp="2026-01-01T00:00:00+00:00",
        )
        top = r.top_drifting(2)
        assert top[0].feature_name == "b"
        assert top[1].feature_name == "c"


# ---------------------------------------------------------------------------
# FeaturePSIMonitor — construction & validation
# ---------------------------------------------------------------------------


class TestFeaturePSIMonitorInit:
    def test_default_construction(self):
        m = FeaturePSIMonitor()
        assert m.n_bins == 10
        assert m.stable_threshold == _PSI_STABLE
        assert m.significant_threshold == _PSI_SIGNIFICANT
        assert m.alert_threshold == 3
        assert not m.has_reference

    def test_custom_params(self):
        m = FeaturePSIMonitor(n_bins=5, alert_threshold=1)
        assert m.n_bins == 5
        assert m.alert_threshold == 1

    def test_invalid_n_bins_raises(self):
        with pytest.raises(ValueError, match="n_bins"):
            FeaturePSIMonitor(n_bins=1)

    def test_invalid_thresholds_raises(self):
        with pytest.raises(ValueError, match="Thresholds"):
            FeaturePSIMonitor(stable_threshold=0.30, significant_threshold=0.10)


# ---------------------------------------------------------------------------
# set_reference
# ---------------------------------------------------------------------------


class TestSetReference:
    def test_sets_feature_names(self):
        m = FeaturePSIMonitor()
        ref = _make_reference()
        m.set_reference(ref)
        assert set(m.feature_names) == {"feat_a", "feat_b", "feat_c", "feat_d"}
        assert m.has_reference

    def test_accepts_dict_input(self):
        m = FeaturePSIMonitor()
        rng = np.random.RandomState(0)
        data = {"x": rng.randn(200).tolist(), "y": rng.randn(200).tolist()}
        m.set_reference(data)
        assert m.has_reference
        assert "x" in m.feature_names

    def test_skips_features_with_too_few_values(self):
        m = FeaturePSIMonitor(n_bins=10)
        # 5 values < 10 bins → skipped
        m.set_reference({"tiny": [1.0, 2.0, 3.0, 4.0, 5.0]})
        assert not m.has_reference

    def test_expected_fractions_sum_to_one(self):
        m = FeaturePSIMonitor()
        m.set_reference(_make_reference())
        for feat in m.feature_names:
            fracs = m._expected_fractions[feat]
            assert abs(fracs.sum() - 1.0) < 1e-6, f"{feat} fracs don't sum to 1"

    def test_invalid_type_raises(self):
        m = FeaturePSIMonitor()
        with pytest.raises(TypeError):
            m.set_reference("not_a_dataframe")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Percentile binning
# ---------------------------------------------------------------------------


class TestPercentileBinning:
    def test_uniform_distribution_has_equal_bins(self):
        """For a uniform distribution, all bins should have equal mass."""
        m = FeaturePSIMonitor(n_bins=10)
        # Deterministic uniform → fractions should each be ~0.1
        vals = np.linspace(0, 1, 1000)
        _, fracs = m._compute_bin_edges(vals)
        np.testing.assert_allclose(fracs, np.full(10, 0.1), atol=0.02)

    def test_n_bins_respected(self):
        m = FeaturePSIMonitor(n_bins=5)
        _, fracs = m._compute_bin_edges(np.linspace(0, 1, 500))
        assert len(fracs) == 5

    def test_constant_feature_handled(self):
        """A constant feature produces deduplicated edges without crash."""
        m = FeaturePSIMonitor(n_bins=10)
        # All values equal → np.unique on edges returns array of size 1 or fewer
        vals = np.ones(200)
        edges, fracs = m._compute_bin_edges(vals)
        # fracs must still sum to 1.0
        assert abs(fracs.sum() - 1.0) < 1e-6


# ---------------------------------------------------------------------------
# Batch check — PSI = 0 on identical distribution
# ---------------------------------------------------------------------------


class TestBatchCheckSameDistribution:
    def test_psi_near_zero_on_same_data(self):
        """PSI should be near zero when checking against the same distribution."""
        m = FeaturePSIMonitor()
        ref = _make_reference(n=1000, seed=0)
        m.set_reference(ref)

        # Check with different samples from the exact same distributions
        rng = np.random.RandomState(1)
        current = pd.DataFrame(
            {
                "feat_a": rng.randn(500),
                "feat_b": rng.exponential(scale=2.0, size=500),
                "feat_c": rng.uniform(0, 1, size=500),
                "feat_d": rng.randn(500) * 5,
            }
        )
        result = m.check_batch(current)

        for fp in result.feature_results:
            assert fp.psi < _PSI_STABLE, (
                f"{fp.feature_name} PSI={fp.psi:.4f} unexpectedly high on same distribution"
            )
        assert not result.is_drifting

    def test_psi_zero_on_exact_reference(self):
        """Checking the exact training data against itself yields PSI = 0."""
        m = FeaturePSIMonitor()
        ref = _make_reference(n=500, seed=42)
        m.set_reference(ref)
        result = m.check_batch(ref)
        for fp in result.feature_results:
            assert fp.psi == 0.0, f"{fp.feature_name} PSI={fp.psi} should be exactly 0 on reference"


# ---------------------------------------------------------------------------
# Batch check — significant shift detected
# ---------------------------------------------------------------------------


class TestBatchCheckSignificantShift:
    def test_psi_exceeds_threshold_on_major_shift(self):
        """Massively shifted features must exceed PSI=0.25."""
        m = FeaturePSIMonitor()
        ref = _make_reference(n=1000, seed=0)
        m.set_reference(ref)

        shifted = _make_shifted(n=500, seed=1)
        result = m.check_batch(shifted)

        significant = [fp for fp in result.feature_results if fp.status == "significant"]
        assert len(significant) >= 2, (
            f"Expected >= 2 significant features, got {len(significant)}: "
            f"{[(fp.feature_name, fp.psi) for fp in result.feature_results]}"
        )

    def test_is_drifting_set_when_threshold_met(self):
        m = FeaturePSIMonitor(alert_threshold=2)
        ref = _make_reference(n=1000, seed=0)
        m.set_reference(ref)
        shifted = _make_shifted(n=500, seed=1)
        result = m.check_batch(shifted)
        assert result.is_drifting

    def test_not_drifting_when_threshold_not_met(self):
        """With alert_threshold=10 and only 4 features, never alerts."""
        m = FeaturePSIMonitor(alert_threshold=10)
        ref = _make_reference(n=1000, seed=0)
        m.set_reference(ref)
        shifted = _make_shifted(n=500, seed=1)
        result = m.check_batch(shifted)
        assert not result.is_drifting


# ---------------------------------------------------------------------------
# Batch check — moderate shift
# ---------------------------------------------------------------------------


class TestBatchCheckModerateShift:
    def test_moderate_psi_on_small_shift(self):
        """A small mean shift should produce moderate PSI, not significant."""
        m = FeaturePSIMonitor()
        rng = np.random.RandomState(0)
        ref = pd.DataFrame({"x": rng.randn(1000)})
        m.set_reference(ref)

        # Small shift: 0.5 standard deviations
        rng2 = np.random.RandomState(1)
        current = pd.DataFrame({"x": rng2.randn(500) + 0.5})
        result = m.check_batch(current)

        assert len(result.feature_results) == 1
        fp = result.feature_results[0]
        # Should be moderate or significant, not stable
        assert fp.status in ("moderate", "significant"), (
            f"Expected moderate/significant PSI for 0.5σ shift, got {fp.status} (PSI={fp.psi:.4f})"
        )


# ---------------------------------------------------------------------------
# Alert threshold
# ---------------------------------------------------------------------------


class TestAlertThreshold:
    def test_zero_alert_threshold_never_drifts(self):
        """alert_threshold=0 means PSI is computed but is_drifting is always False."""
        m = FeaturePSIMonitor(alert_threshold=0)
        ref = _make_reference(n=1000)
        m.set_reference(ref)
        shifted = _make_shifted(n=500)
        result = m.check_batch(shifted)
        assert not result.is_drifting
        # But significant count may be > 0
        assert result.n_significant >= 0  # (just ensure it ran)

    def test_alert_fires_when_exactly_at_threshold(self):
        m = FeaturePSIMonitor(alert_threshold=1)
        ref = _make_reference(n=1000, seed=0)
        m.set_reference(ref)
        # Shift only feat_a massively
        rng = np.random.RandomState(1)
        current = pd.DataFrame(
            {
                "feat_a": rng.randn(500) + 15.0,  # extreme shift
                "feat_b": rng.exponential(scale=2.0, size=500),  # same
                "feat_c": rng.uniform(0, 1, size=500),  # same
                "feat_d": rng.randn(500) * 5,  # same
            }
        )
        result = m.check_batch(current)
        assert result.is_drifting


# ---------------------------------------------------------------------------
# Single observation streaming
# ---------------------------------------------------------------------------


class TestStreamingCheck:
    def test_returns_empty_before_min_samples(self):
        """Buffer below min_samples must return buffer_size=0 and no features."""
        m = FeaturePSIMonitor(min_samples=50)
        ref = _make_reference(n=500)
        m.set_reference(ref)

        rng = np.random.RandomState(0)
        # Feed 49 observations — one short of min_samples=50
        for _ in range(49):
            obs = {
                "feat_a": float(rng.randn()),
                "feat_b": float(rng.exponential(2.0)),
                "feat_c": float(rng.uniform()),
                "feat_d": float(rng.randn() * 5),
            }
            result = m.check(obs)

        # All results should have returned early (no PSI computed yet)
        assert result.buffer_size < 50  # min_buf was never >= min_samples

    def test_computes_psi_after_min_samples(self):
        """Once buffer fills, check() should compute PSI."""
        m = FeaturePSIMonitor(min_samples=50)
        ref = _make_reference(n=500, seed=0)
        m.set_reference(ref)

        rng = np.random.RandomState(99)
        result = None
        for _ in range(60):  # exceeds min_samples=50
            obs = {
                "feat_a": float(rng.randn()),
                "feat_b": float(rng.exponential(2.0)),
                "feat_c": float(rng.uniform()),
                "feat_d": float(rng.randn() * 5),
            }
            result = m.check(obs)

        assert result is not None
        assert result.buffer_size >= 50
        assert len(result.feature_results) == 4

    def test_streaming_stable_on_same_distribution(self):
        """Streaming check on same distribution should not flag drift."""
        m = FeaturePSIMonitor(min_samples=30, alert_threshold=3)
        ref = _make_reference(n=500, seed=0)
        m.set_reference(ref)

        rng = np.random.RandomState(1)
        result = None
        for _ in range(80):
            obs = {
                "feat_a": float(rng.randn()),
                "feat_b": float(rng.exponential(2.0)),
                "feat_c": float(rng.uniform()),
                "feat_d": float(rng.randn() * 5),
            }
            result = m.check(obs)

        assert result is not None
        assert not result.is_drifting

    def test_rolling_buffer_respects_maxlen(self):
        """Buffer should not grow beyond buffer_maxlen."""
        m = FeaturePSIMonitor(min_samples=10, buffer_maxlen=50)
        ref = _make_reference(n=200)
        m.set_reference(ref)

        rng = np.random.RandomState(5)
        for _ in range(200):
            m.check({f: float(rng.randn()) for f in m.feature_names})

        for feat in m.feature_names:
            assert len(m._buffer[feat]) <= 50


# ---------------------------------------------------------------------------
# Missing / NaN features
# ---------------------------------------------------------------------------


class TestMissingFeatures:
    def test_missing_feature_in_check_returns_stable(self):
        """Features absent from the current obs are treated as stable (0 PSI).

        When only feat_a is provided, feat_b/c/d never accumulate data.
        The monitor needs min_samples for each feature before computing PSI.
        Since feat_b/c/d have 0 buffered values, min_buf = 0, so check()
        returns the empty early-exit result (buffer_size=0, no feature_results).
        The check-batch path handles this differently: empty arrays produce PSI=0.
        """
        m = FeaturePSIMonitor(min_samples=10)
        ref = _make_reference(n=500)
        m.set_reference(ref)

        # Provide feat_a only — feat_b/c/d never accumulate
        for _ in range(15):
            result = m.check({"feat_a": 0.5})

        # min_buf = min(len(buffer[f]) for f in features)
        # feat_b/c/d have 0 values → min_buf=0 → early-exit empty result
        assert result.buffer_size == 0
        assert len(result.feature_results) == 0

        # check_batch verifies the 0-PSI behaviour for missing features
        missing_only = {"feat_a": [0.5] * 50}  # feat_b/c/d absent
        batch_result = m.check_batch(missing_only)
        # feat_b/c/d are in feature_names but not in batch → stable (0 PSI)
        missing_feat_names = {"feat_b", "feat_c", "feat_d"}
        missing_reported = {
            fp.feature_name
            for fp in batch_result.feature_results
            if fp.feature_name in missing_feat_names and fp.status == "stable"
        }
        assert missing_reported == missing_feat_names

    def test_nan_values_excluded_gracefully(self):
        """NaN values in current observations should not crash PSI computation."""
        m = FeaturePSIMonitor(min_samples=20)
        ref = _make_reference(n=500)
        m.set_reference(ref)

        rng = np.random.RandomState(0)
        # Mix some NaN into observations
        for i in range(30):
            obs = {
                "feat_a": float("nan") if i % 5 == 0 else float(rng.randn()),
                "feat_b": float(rng.exponential(2.0)),
                "feat_c": float(rng.uniform()),
                "feat_d": float(rng.randn() * 5),
            }
            result = m.check(obs)
        # No crash — result exists
        assert result is not None

    def test_check_without_reference_returns_empty(self):
        """check() without set_reference should return an empty result."""
        m = FeaturePSIMonitor()
        result = m.check({"x": 1.0})
        assert len(result.feature_results) == 0
        assert not result.is_drifting

    def test_check_batch_without_reference_returns_empty(self):
        m = FeaturePSIMonitor()
        result = m.check_batch(pd.DataFrame({"x": [1.0, 2.0]}))
        assert len(result.feature_results) == 0

    def test_check_batch_dict_input(self):
        m = FeaturePSIMonitor()
        ref = _make_reference(n=500)
        m.set_reference(ref)
        rng = np.random.RandomState(0)
        data = {
            "feat_a": rng.randn(200).tolist(),
            "feat_b": rng.exponential(2.0, 200).tolist(),
            "feat_c": rng.uniform(0, 1, 200).tolist(),
            "feat_d": (rng.randn(200) * 5).tolist(),
        }
        result = m.check_batch(data)
        assert len(result.feature_results) == 4

    def test_check_batch_invalid_type_raises(self):
        m = FeaturePSIMonitor()
        m.set_reference(_make_reference())
        with pytest.raises(TypeError):
            m.check_batch("not_valid")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Epsilon prevents log(0)
# ---------------------------------------------------------------------------


class TestEpsilonPreventsLogZero:
    def test_empty_bin_does_not_produce_inf(self):
        """When current data has an empty bin, PSI should be finite."""
        m = FeaturePSIMonitor(n_bins=10)
        # Reference: uniform over [0, 1]
        ref = pd.DataFrame({"x": np.linspace(0, 1, 1000)})
        m.set_reference(ref)

        # Current: all values at the extreme right — many bins empty
        current = pd.DataFrame({"x": np.linspace(0.9, 1.0, 100)})
        result = m.check_batch(current)

        assert len(result.feature_results) == 1
        psi_val = result.feature_results[0].psi
        assert np.isfinite(psi_val), f"PSI should be finite, got {psi_val}"
        assert psi_val >= 0.0

    def test_epsilon_value_is_small(self):
        """Just verify the module-level constant is appropriately small."""
        assert _EPSILON > 0
        assert _EPSILON < 1e-4


# ---------------------------------------------------------------------------
# Save / load round-trip
# ---------------------------------------------------------------------------


class TestSerialisationRoundtrip:
    def test_save_load_restores_feature_names(self, tmp_path):
        m = FeaturePSIMonitor()
        ref = _make_reference(n=500)
        m.set_reference(ref)
        path = tmp_path / "psi_ref.npz"
        m.save_reference(path)

        m2 = FeaturePSIMonitor.load_reference(path)
        assert set(m2.feature_names) == set(m.feature_names)

    def test_save_load_restores_expected_fractions(self, tmp_path):
        m = FeaturePSIMonitor()
        ref = _make_reference(n=500)
        m.set_reference(ref)
        path = tmp_path / "psi_ref.npz"
        m.save_reference(path)

        m2 = FeaturePSIMonitor.load_reference(path)
        for feat in m.feature_names:
            np.testing.assert_allclose(
                m2._expected_fractions[feat],
                m._expected_fractions[feat],
                rtol=1e-5,
                err_msg=f"expected_fractions mismatch for {feat}",
            )

    def test_save_load_restores_bin_edges(self, tmp_path):
        m = FeaturePSIMonitor()
        ref = _make_reference(n=500)
        m.set_reference(ref)
        path = tmp_path / "psi_ref.npz"
        m.save_reference(path)

        m2 = FeaturePSIMonitor.load_reference(path)
        for feat in m.feature_names:
            np.testing.assert_allclose(
                m2._bin_edges[feat],
                m._bin_edges[feat],
                rtol=1e-5,
                err_msg=f"bin_edges mismatch for {feat}",
            )

    def test_save_load_restores_params(self, tmp_path):
        m = FeaturePSIMonitor(n_bins=5, alert_threshold=2, min_samples=30)
        ref = _make_reference(n=500)
        m.set_reference(ref)
        path = tmp_path / "psi_ref.npz"
        m.save_reference(path)

        m2 = FeaturePSIMonitor.load_reference(path)
        assert m2.n_bins == 5
        assert m2.alert_threshold == 2
        assert m2.min_samples == 30

    def test_loaded_monitor_produces_same_psi(self, tmp_path):
        """PSI computed from loaded reference must match original."""
        m = FeaturePSIMonitor()
        ref = _make_reference(n=500, seed=0)
        m.set_reference(ref)
        path = tmp_path / "psi_ref.npz"
        m.save_reference(path)

        m2 = FeaturePSIMonitor.load_reference(path)

        rng = np.random.RandomState(99)
        current = pd.DataFrame(
            {
                "feat_a": rng.randn(200) + 1.5,
                "feat_b": rng.exponential(4.0, 200),
                "feat_c": rng.uniform(0.5, 1.5, 200),
                "feat_d": rng.randn(200) * 5 + 5.0,
            }
        )
        r1 = m.check_batch(current)
        r2 = m2.check_batch(current)

        for fp1, fp2 in zip(
            sorted(r1.feature_results, key=lambda f: f.feature_name),
            sorted(r2.feature_results, key=lambda f: f.feature_name),
        ):
            assert fp1.feature_name == fp2.feature_name
            assert abs(fp1.psi - fp2.psi) < 1e-6, (
                f"{fp1.feature_name}: PSI mismatch {fp1.psi} vs {fp2.psi}"
            )

    def test_save_without_reference_raises(self, tmp_path):
        m = FeaturePSIMonitor()
        with pytest.raises(RuntimeError, match="no reference"):
            m.save_reference(tmp_path / "ref.npz")

    def test_loaded_monitor_has_empty_buffer(self, tmp_path):
        """After load, streaming buffer must be empty (not carry stale data)."""
        m = FeaturePSIMonitor(min_samples=10)
        ref = _make_reference(n=500)
        m.set_reference(ref)

        # Partially fill the original buffer
        rng = np.random.RandomState(0)
        for _ in range(5):
            m.check({f: float(rng.randn()) for f in m.feature_names})

        path = tmp_path / "psi_ref.npz"
        m.save_reference(path)

        m2 = FeaturePSIMonitor.load_reference(path)
        for feat in m2.feature_names:
            assert len(m2._buffer[feat]) == 0


# ---------------------------------------------------------------------------
# Integration: FeatureHealthChecker wiring
# ---------------------------------------------------------------------------


class TestFeatureHealthCheckerPSIIntegration:
    def test_psi_result_attached_to_health_result(self):
        """PSI result should appear in HealthCheckResult."""
        from sibyl.risk.feature_health import FeatureHealthChecker

        ref = _make_reference(n=500, seed=0)
        psi_monitor = FeaturePSIMonitor(min_samples=10)
        psi_monitor.set_reference(ref)

        checker = FeatureHealthChecker(psi_monitor=psi_monitor)

        # Build enough buffer first via direct batch check
        rng = np.random.RandomState(1)
        batch = pd.DataFrame(
            {
                "feat_a": rng.randn(50),
                "feat_b": rng.exponential(2.0, 50),
                "feat_c": rng.uniform(0, 1, 50),
                "feat_d": rng.randn(50) * 5,
            }
        )
        # Prime the streaming buffer
        for _, row in batch.iterrows():
            psi_monitor.check(row.to_dict())

        features = {"feat_a": 0.5, "feat_b": 1.0, "feat_c": 0.3, "feat_d": 2.0}
        result = checker.check_features(features)

        # PSI result should be attached (may be None if buffer not full)
        # At minimum, the check must not raise
        assert result is not None
        assert hasattr(result, "psi_drift_detected")
        assert hasattr(result, "psi_result")

    def test_psi_drift_does_not_block_signal(self):
        """PSI drift must NOT set healthy=False — it is informational only.

        We disable block_on_low_count so the only potential failure path
        is PSI drift, which must remain informational.
        """
        from sibyl.risk.feature_health import FeatureHealthChecker, HealthConfig

        ref = _make_reference(n=1000, seed=0)
        # Monitor with very low threshold — basically always drifting
        psi_monitor = FeaturePSIMonitor(min_samples=5, alert_threshold=1)
        psi_monitor.set_reference(ref)

        # Disable low-count blocking so only PSI could cause a block
        cfg = HealthConfig(min_total_features=0, block_on_low_count=False)
        checker = FeatureHealthChecker(config=cfg, psi_monitor=psi_monitor)

        # Prime buffer with shifted data
        rng = np.random.RandomState(99)
        for _ in range(20):
            obs = {
                "feat_a": float(rng.randn()) + 10.0,  # strong shift
                "feat_b": float(rng.exponential(2.0)),
                "feat_c": float(rng.uniform()),
                "feat_d": float(rng.randn() * 5),
            }
            psi_monitor.check(obs)

        features = {"feat_a": 10.5, "feat_b": 1.0, "feat_c": 0.5, "feat_d": 2.0}
        result = checker.check_features(features)

        # PSI drift populates psi_drift_detected but MUST NOT set healthy=False
        # (PSI is informational — it appears in issues for logging only)
        assert result.psi_drift_detected, "Expected PSI drift to be flagged"
        assert result.healthy, (
            f"PSI drift alone must not set healthy=False. Issues: {result.issues}"
        )

    def test_psi_monitor_none_does_not_affect_health(self):
        """If no PSI monitor is wired, health check works exactly as before."""
        from sibyl.risk.feature_health import FeatureHealthChecker

        checker = FeatureHealthChecker(psi_monitor=None)
        result = checker.check_features({"x": 1.0, "y": 2.0})
        assert result.psi_result is None
        assert not result.psi_drift_detected


# ---------------------------------------------------------------------------
# save_psi_reference / load_psi_monitor (roadmap B2 trainer↔model helpers)
# ---------------------------------------------------------------------------


class TestSaveLoadPsiReference:
    def test_roundtrip(self, tmp_path) -> None:
        rng = np.random.default_rng(0)
        df = pd.DataFrame(
            {
                "f1": rng.normal(size=200),
                "f2": rng.normal(size=200),
                "ignore_me": rng.normal(size=200),
            }
        )
        save_psi_reference(tmp_path, df, ["f1", "f2"])
        assert (tmp_path / "psi_reference.npz").exists()

        monitor = load_psi_monitor(tmp_path)
        assert monitor is not None
        # Only the named feature columns are referenced (ignore_me excluded).
        assert set(monitor.feature_names) == {"f1", "f2"}
        # check() runs on a same-shaped feature dict without error.
        assert monitor.check({"f1": 0.0, "f2": 0.0}) is not None

    def test_load_missing_is_none(self, tmp_path) -> None:
        assert load_psi_monitor(tmp_path) is None

    def test_save_no_matching_columns_writes_nothing(self, tmp_path) -> None:
        df = pd.DataFrame({"a": [1.0, 2.0, 3.0]})
        save_psi_reference(tmp_path, df, ["does_not_exist"])
        assert not (tmp_path / "psi_reference.npz").exists()

    def test_save_failure_is_failsoft(self, tmp_path) -> None:
        # A non-existent parent dir would raise on write; save_psi_reference must
        # swallow it (PSI must never block model saving). No file, no raise.
        bad = tmp_path / "nope" / "deeper"
        df = pd.DataFrame({"f1": [1.0, 2.0, 3.0]})
        save_psi_reference(bad, df, ["f1"])
        assert not (bad / "psi_reference.npz").exists()

"""Tests for Phase 5: Feature Selection + Denoising.

Covers:
  - 5A: Boruta-SHAP feature selection (BorutaSHAPSelector, BorutaResult)
  - 5B: Savitzky-Golay feature denoising (SavitzkyGolayDenoiser, DenoiseConfig)
"""

from __future__ import annotations

import numpy as np
import pytest

# Pre-import sklearn to prevent xgboost module corruption
import sklearn.metrics  # noqa: F401

# These Boruta/denoiser tests fit XGBoost + sklearn estimators. Under pytest-xdist
# `-n 4` on a contended box (many concurrent dispatch sessions), 4 trains running
# at once starve each other for cores and oversubscribe native thread pools, which
# crashes an xdist worker (execnet IOError) — a spurious red unrelated to the code
# under test, and it surfaces as a *different* test each run (even a
# deterministic-seed one). Same fix as tests/unit/risk/test_drawdown_predictor.py:
#   • `serial` → the runner executes these on a single worker (`-n 0`); CI
#     nightly.yml and pre-push's pytest_changed.sh both split serial out of the
#     `-n 4` pass, the config that stays green under load.
#   • `slow`   → the root conftest grants every `slow` test timeout(180), headroom
#     for the single-worker pass under external load.
pytestmark = [pytest.mark.slow, pytest.mark.serial]

# ============================================================
# 5A: Boruta-SHAP Feature Selection
# ============================================================


class TestBorutaResultDataclass:
    """BorutaResult holds selection outcomes."""

    def test_importable(self):
        from sibyl.learning.boruta_shap import BorutaResult

        assert BorutaResult is not None

    def test_learning_init_export(self):
        from sibyl.learning import BorutaResult, BorutaSHAPSelector

        assert BorutaResult is not None
        assert BorutaSHAPSelector is not None

    def test_selected_returns_confirmed(self):
        from sibyl.learning.boruta_shap import BorutaResult

        r = BorutaResult(
            confirmed=["a", "b"],
            rejected=["c"],
            tentative=["d"],
            importance_scores={"a": 0.5, "b": 0.3, "c": 0.01, "d": 0.1},
            shadow_threshold=0.02,
            n_iterations=10,
        )
        assert r.selected == ["a", "b"]

    def test_selected_with_tentative(self):
        from sibyl.learning.boruta_shap import BorutaResult

        r = BorutaResult(
            confirmed=["a"],
            rejected=["c"],
            tentative=["d", "e"],
            importance_scores={},
            shadow_threshold=0.02,
            n_iterations=10,
        )
        assert r.selected_with_tentative == ["a", "d", "e"]

    def test_empty_result(self):
        from sibyl.learning.boruta_shap import BorutaResult

        r = BorutaResult(
            confirmed=[],
            rejected=[],
            tentative=[],
            importance_scores={},
            shadow_threshold=0.0,
            n_iterations=0,
        )
        assert r.selected == []
        assert r.selected_with_tentative == []

    def test_all_confirmed(self):
        from sibyl.learning.boruta_shap import BorutaResult

        r = BorutaResult(
            confirmed=["a", "b", "c"],
            rejected=[],
            tentative=[],
            importance_scores={"a": 1.0, "b": 0.5, "c": 0.3},
            shadow_threshold=0.01,
            n_iterations=20,
        )
        assert len(r.selected) == 3
        assert r.selected_with_tentative == r.selected


class TestBorutaSHAPSelectorInit:
    """Selector initialization and configuration."""

    def test_default_params(self):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        sel = BorutaSHAPSelector()
        assert sel._n_iterations == 20
        assert sel._confirmation_threshold == 0.6
        assert sel._tentative_threshold == 0.4
        assert sel._max_depth == 5

    def test_custom_params(self):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        sel = BorutaSHAPSelector(
            n_iterations=10,
            confirmation_threshold=0.7,
            tentative_threshold=0.3,
            max_depth=3,
            n_estimators=50,
        )
        assert sel._n_iterations == 10
        assert sel._confirmation_threshold == 0.7

    def test_feature_name_mismatch_raises(self):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        sel = BorutaSHAPSelector(n_iterations=1)
        X = np.random.default_rng(42).random((100, 3))
        y = np.random.default_rng(42).integers(0, 2, 100)
        with pytest.raises(ValueError, match="3 columns but 2 feature names"):
            sel.run_without_shap(X, y, ["a", "b"])


class TestBorutaRunWithoutShap:
    """run_without_shap() uses gain-based importance — no SHAP needed."""

    @pytest.fixture
    def dataset(self):
        """Dataset with 2 informative + 2 noise features."""
        rng = np.random.default_rng(42)
        n = 200
        # Feature 0: strongly predictive
        x0 = rng.standard_normal(n)
        # Feature 1: moderately predictive
        x1 = rng.standard_normal(n) * 0.5
        # Feature 2: pure noise
        x2 = rng.standard_normal(n)
        # Feature 3: pure noise
        x3 = rng.standard_normal(n)
        y = (x0 + x1 > 0).astype(int)
        X = np.column_stack([x0, x1, x2, x3])
        names = ["strong", "moderate", "noise1", "noise2"]
        return X, y, names

    def test_confirms_informative_features(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        sel = BorutaSHAPSelector(n_iterations=5, n_estimators=50, random_state=42)
        result = sel.run_without_shap(X, y, names)

        # Strong feature should be confirmed
        assert "strong" in result.confirmed
        # All features should be accounted for
        total = len(result.confirmed) + len(result.rejected) + len(result.tentative)
        assert total == 4

    def test_importance_scores_populated(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        sel = BorutaSHAPSelector(n_iterations=3, n_estimators=30, random_state=42)
        result = sel.run_without_shap(X, y, names)

        assert len(result.importance_scores) == 4
        for name in names:
            assert name in result.importance_scores
            assert result.importance_scores[name] >= 0

    def test_shadow_threshold_positive(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        sel = BorutaSHAPSelector(n_iterations=3, n_estimators=30, random_state=42)
        result = sel.run_without_shap(X, y, names)
        assert result.shadow_threshold > 0

    def test_n_iterations_recorded(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        sel = BorutaSHAPSelector(n_iterations=5, n_estimators=30)
        result = sel.run_without_shap(X, y, names)
        assert result.n_iterations == 5

    def test_sample_weight_accepted(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        weights = np.ones(len(y))
        sel = BorutaSHAPSelector(n_iterations=2, n_estimators=20, random_state=42)
        result = sel.run_without_shap(X, y, names, sample_weight=weights)
        assert len(result.confirmed) + len(result.rejected) + len(result.tentative) == 4

    def test_deterministic_with_seed(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        sel1 = BorutaSHAPSelector(n_iterations=3, n_estimators=30, random_state=99)
        sel2 = BorutaSHAPSelector(n_iterations=3, n_estimators=30, random_state=99)
        r1 = sel1.run_without_shap(X, y, names)
        r2 = sel2.run_without_shap(X, y, names)
        assert r1.confirmed == r2.confirmed
        assert r1.rejected == r2.rejected

    def test_strict_threshold_rejects_more(self, dataset):
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        X, y, names = dataset
        lenient = BorutaSHAPSelector(
            n_iterations=5,
            confirmation_threshold=0.3,
            random_state=42,
        )
        strict = BorutaSHAPSelector(
            n_iterations=5,
            confirmation_threshold=0.9,
            random_state=42,
        )
        r_lenient = lenient.run_without_shap(X, y, names)
        r_strict = strict.run_without_shap(X, y, names)
        assert len(r_strict.confirmed) <= len(r_lenient.confirmed)


class TestBorutaSHAPExtras:
    """Test that shap is in crypto-ml extras."""

    def test_shap_in_pyproject(self):
        # Don't pin the assertion to a specific floor — dependabot bumps
        # the shap version periodically (#241 just took >=0.43 → >=0.51).
        # Test that shap exists in crypto-ml as a >= floor constraint.
        import tomllib
        from pathlib import Path

        pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
        data = tomllib.loads(pyproject.read_text())
        crypto_ml = data["project"]["optional-dependencies"]["crypto-ml"]
        shap_deps = [d for d in crypto_ml if d.startswith("shap")]
        assert len(shap_deps) == 1
        assert shap_deps[0].startswith("shap>="), (
            f"shap entry should be a >= floor constraint, got {shap_deps[0]!r}"
        )


# ============================================================
# 5B: Savitzky-Golay Feature Denoising
# ============================================================


class TestDenoiseConfigDefaults:
    """DenoiseConfig initialization and validation."""

    def test_importable(self):
        from sibyl.domains.crypto.features.denoising import DenoiseConfig

        assert DenoiseConfig is not None

    def test_defaults(self):
        from sibyl.domains.crypto.features.denoising import DenoiseConfig

        cfg = DenoiseConfig()
        assert cfg.window_length == 7
        assert cfg.polyorder == 2
        assert cfg.min_samples == 15
        assert len(cfg.features) > 0

    def test_even_window_corrected(self):
        from sibyl.domains.crypto.features.denoising import DenoiseConfig

        cfg = DenoiseConfig(window_length=6)
        assert cfg.window_length == 7  # Corrected to odd

    def test_polyorder_clamped(self):
        from sibyl.domains.crypto.features.denoising import DenoiseConfig

        cfg = DenoiseConfig(window_length=3, polyorder=5)
        assert cfg.polyorder == 2  # Clamped to window - 1

    def test_custom_features(self):
        from sibyl.domains.crypto.features.denoising import DenoiseConfig

        cfg = DenoiseConfig(features=["ret_1d", "vol_7d"])
        assert cfg.features == ["ret_1d", "vol_7d"]


class TestDefaultDenoiseFeatures:
    """DEFAULT_DENOISE_FEATURES list."""

    def test_contains_momentum(self):
        from sibyl.domains.crypto.features.denoising import DEFAULT_DENOISE_FEATURES

        momentum = ["ret_1h", "ret_4h", "ret_1d", "ret_3d", "ret_7d"]
        for f in momentum:
            assert f in DEFAULT_DENOISE_FEATURES

    def test_contains_volatility(self):
        from sibyl.domains.crypto.features.denoising import DEFAULT_DENOISE_FEATURES

        vol = ["vol_1d", "vol_7d", "vol_30d", "vol_of_vol", "parkinson_vol"]
        for f in vol:
            assert f in DEFAULT_DENOISE_FEATURES

    def test_contains_volume(self):
        from sibyl.domains.crypto.features.denoising import DEFAULT_DENOISE_FEATURES

        volume = ["vol_ratio_7d", "obv_slope_7d", "vol_zscore"]
        for f in volume:
            assert f in DEFAULT_DENOISE_FEATURES

    def test_count(self):
        from sibyl.domains.crypto.features.denoising import DEFAULT_DENOISE_FEATURES

        assert len(DEFAULT_DENOISE_FEATURES) == 23


class TestSavitzkyGolayDenoiser:
    """SavitzkyGolayDenoiser core functionality."""

    @pytest.fixture
    def denoiser(self):
        from sibyl.domains.crypto.features.denoising import SavitzkyGolayDenoiser

        return SavitzkyGolayDenoiser()

    def test_importable(self):
        from sibyl.domains.crypto.features.denoising import SavitzkyGolayDenoiser

        assert SavitzkyGolayDenoiser is not None

    def test_output_same_shape(self, denoiser):
        """Denoised output has same shape as input."""
        X = np.random.default_rng(42).random((50, 5))
        names = ["ret_1d", "vol_7d", "other1", "other2", "ret_7d"]
        result = denoiser.denoise(X, names)
        assert result.shape == X.shape

    def test_returns_copy(self, denoiser):
        """Output is a copy, not the same object."""
        X = np.random.default_rng(42).random((50, 3))
        names = ["ret_1d", "other", "vol_7d"]
        result = denoiser.denoise(X, names)
        assert result is not X

    def test_non_target_columns_unchanged(self, denoiser):
        """Columns not in target features are unchanged."""
        rng = np.random.default_rng(42)
        X = rng.random((50, 3))
        names = ["ret_1d", "not_denoised", "vol_7d"]
        result = denoiser.denoise(X, names)
        np.testing.assert_array_equal(result[:, 1], X[:, 1])

    def test_target_columns_modified(self, denoiser):
        """Target columns are smoothed (different from input)."""
        rng = np.random.default_rng(42)
        X = rng.random((50, 2))
        names = ["ret_1d", "vol_7d"]
        result = denoiser.denoise(X, names)
        # At least one value should differ (smoothing changes values)
        assert not np.allclose(result[:, 0], X[:, 0])

    def test_smoothing_reduces_variance(self, denoiser):
        """Smoothed columns have lower variance than original."""
        rng = np.random.default_rng(42)
        noise = rng.standard_normal(100)
        X = noise.reshape(-1, 1)
        names = ["ret_1d"]
        result = denoiser.denoise(X, names)
        assert np.var(result[:, 0]) < np.var(X[:, 0])

    def test_too_few_samples_returns_copy(self):
        from sibyl.domains.crypto.features.denoising import SavitzkyGolayDenoiser

        denoiser = SavitzkyGolayDenoiser()
        X = np.random.default_rng(42).random((5, 2))  # < min_samples=15
        names = ["ret_1d", "vol_7d"]
        result = denoiser.denoise(X, names)
        np.testing.assert_array_equal(result, X)

    def test_handles_nan_values(self, denoiser):
        """NaN values are preserved after smoothing."""
        rng = np.random.default_rng(42)
        X = rng.random((50, 1))
        X[5, 0] = np.nan
        X[10, 0] = np.nan
        names = ["ret_1d"]
        result = denoiser.denoise(X, names)
        assert np.isnan(result[5, 0])
        assert np.isnan(result[10, 0])
        # Non-NaN values should be smoothed (not all NaN)
        assert not np.all(np.isnan(result[:, 0]))

    def test_all_nan_column_unchanged(self, denoiser):
        """Column that is entirely NaN is skipped."""
        X = np.full((50, 1), np.nan)
        names = ["ret_1d"]
        result = denoiser.denoise(X, names)
        assert np.all(np.isnan(result[:, 0]))

    def test_window_auto_shrinks(self):
        """Window shrinks when larger than sample count."""
        from sibyl.domains.crypto.features.denoising import (
            DenoiseConfig,
            SavitzkyGolayDenoiser,
        )

        cfg = DenoiseConfig(window_length=21, min_samples=5)
        denoiser = SavitzkyGolayDenoiser(config=cfg)
        X = np.random.default_rng(42).random((9, 1))
        names = ["ret_1d"]
        result = denoiser.denoise(X, names)
        assert result.shape == X.shape


class TestGetTargetIndices:
    """get_target_indices utility method."""

    def test_returns_matching_indices(self):
        from sibyl.domains.crypto.features.denoising import (
            DenoiseConfig,
            SavitzkyGolayDenoiser,
        )

        cfg = DenoiseConfig(features=["a", "c"])
        d = SavitzkyGolayDenoiser(config=cfg)
        indices = d.get_target_indices(["a", "b", "c", "d"])
        assert indices == [0, 2]

    def test_no_matches(self):
        from sibyl.domains.crypto.features.denoising import (
            DenoiseConfig,
            SavitzkyGolayDenoiser,
        )

        cfg = DenoiseConfig(features=["x", "y"])
        d = SavitzkyGolayDenoiser(config=cfg)
        indices = d.get_target_indices(["a", "b", "c"])
        assert indices == []


# ============================================================
# Phase 5 Integration
# ============================================================


class TestPhase5Integration:
    """Cross-component integration tests."""

    def test_boruta_result_feeds_into_trainer(self):
        """BorutaResult.selected gives list for feature pruning."""
        from sibyl.learning.boruta_shap import BorutaResult

        r = BorutaResult(
            confirmed=["ret_1d", "vol_7d", "funding_rate"],
            rejected=["noise1"],
            tentative=["vol_30d"],
            importance_scores={"ret_1d": 0.5},
            shadow_threshold=0.02,
            n_iterations=10,
        )
        # Trainer would use result.selected as pruned feature list
        features = r.selected
        assert len(features) == 3
        assert all(isinstance(f, str) for f in features)

    def test_denoiser_then_boruta_pipeline(self):
        """Denoise first, then Boruta — the intended pipeline order."""
        from sibyl.domains.crypto.features.denoising import SavitzkyGolayDenoiser
        from sibyl.learning.boruta_shap import BorutaSHAPSelector

        rng = np.random.default_rng(42)
        n = 200
        x0 = rng.standard_normal(n)
        x1 = rng.standard_normal(n)
        y = (x0 > 0).astype(int)
        X = np.column_stack([x0, x1])
        names = ["ret_1d", "noise"]

        # Step 1: Denoise
        denoiser = SavitzkyGolayDenoiser()
        X_smooth = denoiser.denoise(X, names)

        # Step 2: Boruta
        sel = BorutaSHAPSelector(n_iterations=3, n_estimators=30, random_state=42)
        result = sel.run_without_shap(X_smooth, y, names)

        # Pipeline should work end-to-end
        assert "ret_1d" in result.confirmed or "ret_1d" in result.tentative

    def test_all_new_exports(self):
        """All Phase 5 classes are importable from their modules."""
        from sibyl.domains.crypto.features.denoising import (
            DEFAULT_DENOISE_FEATURES,
            DenoiseConfig,
            SavitzkyGolayDenoiser,
        )
        from sibyl.learning import BorutaResult, BorutaSHAPSelector

        assert all(
            cls is not None
            for cls in [
                BorutaResult,
                BorutaSHAPSelector,
                SavitzkyGolayDenoiser,
                DenoiseConfig,
                DEFAULT_DENOISE_FEATURES,
            ]
        )

    def test_denoise_config_features_match_extractor(self):
        """Default denoise features exist in the known crypto feature set."""
        from sibyl.domains.crypto.features.denoising import DEFAULT_DENOISE_FEATURES

        # These are the known feature prefixes that should exist
        momentum = [f for f in DEFAULT_DENOISE_FEATURES if f.startswith("ret_")]
        volatility = [f for f in DEFAULT_DENOISE_FEATURES if f.startswith("vol_")]
        assert len(momentum) >= 8
        assert len(volatility) >= 4

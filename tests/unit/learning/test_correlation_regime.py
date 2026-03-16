"""Tests for CorrelationRegimeDetector — cross-asset correlation regime detection."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.learning.correlation_regime import (
    CHARACTER_CALM,
    CHARACTER_CRISIS,
    CHARACTER_TRENDING,
    CHARACTER_VOLATILE,
    REGIME_HIGH_CORR,
    REGIME_LOW_CORR,
    REGIME_NORMAL_CORR,
    CharacterRegimeConfig,
    CharacterRegimeDetector,
    CorrelationRegimeConfig,
    CorrelationRegimeDetector,
    compute_mean_abs_correlation,
)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
class TestCorrelationRegimeConfig:
    def test_defaults(self):
        cfg = CorrelationRegimeConfig()
        assert cfg.n_components == 3
        assert cfg.window == 30
        assert cfg.min_observations == 10
        assert cfg.n_iter == 100
        assert cfg.random_state == 42

    def test_custom_values(self):
        cfg = CorrelationRegimeConfig(
            n_components=2, window=50, min_observations=20, n_iter=200, random_state=7
        )
        assert cfg.n_components == 2
        assert cfg.window == 50
        assert cfg.min_observations == 20
        assert cfg.n_iter == 200
        assert cfg.random_state == 7

    def test_frozen(self):
        cfg = CorrelationRegimeConfig()
        with pytest.raises(AttributeError):
            cfg.window = 99  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
class TestConstants:
    def test_regime_values(self):
        assert REGIME_LOW_CORR == 0
        assert REGIME_NORMAL_CORR == 1
        assert REGIME_HIGH_CORR == 2


# ---------------------------------------------------------------------------
# compute_mean_abs_correlation
# ---------------------------------------------------------------------------
class TestComputeMeanAbsCorrelation:
    def test_identity_returns_zero_single_asset(self):
        """Single asset (N=1) -> 0.0 (no pairs)."""
        returns = np.random.RandomState(42).randn(30, 1)
        assert compute_mean_abs_correlation(returns) == 0.0

    def test_insufficient_rows(self):
        """T < 3 -> 0.0."""
        returns = np.random.RandomState(42).randn(2, 3)
        assert compute_mean_abs_correlation(returns) == 0.0

    def test_perfectly_correlated(self):
        """Two perfectly correlated series -> mean |rho| = 1.0."""
        rng = np.random.RandomState(42)
        x = rng.randn(50)
        returns = np.column_stack([x, x])
        result = compute_mean_abs_correlation(returns, window=50)
        assert abs(result - 1.0) < 1e-10

    def test_perfectly_anticorrelated(self):
        """Two perfectly anti-correlated series -> mean |rho| = 1.0."""
        rng = np.random.RandomState(42)
        x = rng.randn(50)
        returns = np.column_stack([x, -x])
        result = compute_mean_abs_correlation(returns, window=50)
        assert abs(result - 1.0) < 1e-10

    def test_two_assets_basic(self):
        """Two independent assets -> low mean |rho|."""
        rng = np.random.RandomState(42)
        returns = rng.randn(100, 2)
        result = compute_mean_abs_correlation(returns, window=100)
        # Independent: corr should be near 0, certainly < 0.3
        assert 0.0 <= result < 0.3

    def test_many_assets(self):
        """Multiple assets with some correlation."""
        rng = np.random.RandomState(42)
        # Create 5 assets with a common factor
        factor = rng.randn(50)
        returns = np.column_stack([factor + 0.5 * rng.randn(50) for _ in range(5)])
        result = compute_mean_abs_correlation(returns, window=50)
        # Should be moderate-to-high due to common factor
        assert 0.3 < result < 1.0

    def test_window_parameter(self):
        """Window truncates to last N rows."""
        rng = np.random.RandomState(42)
        x = rng.randn(100)
        # First 80 rows: correlated; last 20 rows: independent
        col1 = np.concatenate([x[:80], rng.randn(20)])
        col2 = np.concatenate([x[:80], rng.randn(20)])
        returns = np.column_stack([col1, col2])

        # Window=20 should see uncorrelated tail
        short_window = compute_mean_abs_correlation(returns, window=20)
        # Window=100 should see correlated bulk
        long_window = compute_mean_abs_correlation(returns, window=100)
        assert long_window > short_window

    def test_1d_input_returns_zero(self):
        """1-D input (not a matrix) -> 0.0."""
        returns = np.array([1.0, 2.0, 3.0])
        assert compute_mean_abs_correlation(returns) == 0.0

    def test_zero_variance_asset(self):
        """Asset with zero variance in window -> NaN corr -> handled gracefully."""
        rng = np.random.RandomState(42)
        col1 = rng.randn(30)
        col2 = np.zeros(30)  # zero variance
        returns = np.column_stack([col1, col2])
        result = compute_mean_abs_correlation(returns, window=30)
        # The NaN pair should be filtered out; with only 1 pair that is NaN -> 0.0
        assert result == 0.0


# ---------------------------------------------------------------------------
# CorrelationRegimeDetector — no hmmlearn required
# ---------------------------------------------------------------------------
class TestCorrelationRegimeDetectorNoHMM:
    def test_not_fitted_predict_returns_normal(self):
        det = CorrelationRegimeDetector()
        assert det.predict() == REGIME_NORMAL_CORR

    def test_fitted_property_default_false(self):
        det = CorrelationRegimeDetector()
        assert det.fitted is False

    def test_update_appends(self):
        det = CorrelationRegimeDetector()
        det.update(0.3)
        det.update(0.5)
        assert len(det.history) == 2
        assert det.history == [0.3, 0.5]

    def test_history_deque_maxlen(self):
        cfg = CorrelationRegimeConfig(window=5)
        det = CorrelationRegimeDetector(config=cfg)
        for i in range(10):
            det.update(float(i))
        assert len(det.history) == 5
        assert det.history == [5.0, 6.0, 7.0, 8.0, 9.0]

    def test_save_not_fitted_raises(self, tmp_path):
        det = CorrelationRegimeDetector()
        with pytest.raises(ValueError, match="not fitted"):
            det.save(tmp_path / "model.json")

    def test_config_property(self):
        cfg = CorrelationRegimeConfig(window=42)
        det = CorrelationRegimeDetector(config=cfg)
        assert det.config.window == 42

    def test_default_config(self):
        det = CorrelationRegimeDetector()
        assert det.config.n_components == 3


# ---------------------------------------------------------------------------
# CorrelationRegimeDetector — requires hmmlearn
# ---------------------------------------------------------------------------
class TestCorrelationRegimeDetectorHMM:
    @pytest.fixture(autouse=True)
    def _require_hmmlearn(self):
        pytest.importorskip("hmmlearn")

    @pytest.fixture
    def mixed_series(self):
        """Series with distinct low/normal/high regimes."""
        rng = np.random.RandomState(42)
        low = 0.1 + 0.02 * rng.randn(100)
        normal = 0.4 + 0.03 * rng.randn(100)
        high = 0.85 + 0.02 * rng.randn(100)
        return np.concatenate([low, normal, high])

    @pytest.fixture
    def prefitted_detector(self):
        """Detector with manually set HMM params for deterministic tests.

        Bypasses EM fitting by directly injecting known-good params so
        that regime prediction tests are not at the mercy of EM convergence.
        """
        from hmmlearn.hmm import GaussianHMM

        det = CorrelationRegimeDetector()

        model = GaussianHMM(n_components=3, covariance_type="full")
        # 3 well-separated states: low=0.1, normal=0.45, high=0.85
        model.means_ = np.array([[0.1], [0.45], [0.85]])
        model.covars_ = np.array([[[0.0004]], [[0.0004]], [[0.0004]]])
        model.transmat_ = np.array(
            [
                [0.90, 0.05, 0.05],
                [0.05, 0.90, 0.05],
                [0.05, 0.05, 0.90],
            ]
        )
        model.startprob_ = np.array([1 / 3, 1 / 3, 1 / 3])

        det._model = model
        # States already in ascending order: 0=low, 1=normal, 2=high
        det._state_order = [0, 1, 2]
        det._fitted = True
        return det

    def test_fit_returns_self(self, mixed_series):
        det = CorrelationRegimeDetector()
        result = det.fit(mixed_series)
        assert result is det

    def test_fit_sets_fitted(self, mixed_series):
        det = CorrelationRegimeDetector()
        det.fit(mixed_series)
        assert det.fitted is True

    def test_state_sorting_ascending_mean(self, mixed_series):
        det = CorrelationRegimeDetector()
        det.fit(mixed_series)
        # State order maps raw HMM states to semantic labels
        # state_order[0] should be the HMM state with lowest mean corr
        means = det._model.means_[:, 0]
        ordered_means = [means[s] for s in det._state_order]
        # Ascending: each should be <= next
        for i in range(len(ordered_means) - 1):
            assert ordered_means[i] <= ordered_means[i + 1]

    def test_high_corr_predict_regime_2(self, prefitted_detector):
        """Feed high-correlation history -> should predict regime 2 (high)."""
        det = prefitted_detector
        for _ in range(30):
            det.update(0.85)
        regime = det.predict()
        assert regime == REGIME_HIGH_CORR

    def test_low_corr_predict_regime_0(self, prefitted_detector):
        """Feed low-correlation history -> should predict regime 0 (low)."""
        det = prefitted_detector
        for _ in range(30):
            det.update(0.1)
        regime = det.predict()
        assert regime == REGIME_LOW_CORR

    def test_normal_corr_predict_regime_1(self, prefitted_detector):
        """Feed mid-correlation history -> should predict regime 1 (normal)."""
        det = prefitted_detector
        for _ in range(30):
            det.update(0.45)
        regime = det.predict()
        assert regime == REGIME_NORMAL_CORR

    def test_high_regime_gt_low_regime(self, prefitted_detector):
        """Verify semantic ordering: high-corr regime > low-corr regime."""
        det = prefitted_detector
        for _ in range(30):
            det.update(0.85)
        high = det.predict()

        det2 = CorrelationRegimeDetector()
        det2._model = det._model
        det2._state_order = det._state_order
        det2._fitted = True
        for _ in range(30):
            det2.update(0.1)
        low = det2.predict()

        assert high > low

    def test_insufficient_history_returns_normal(self, mixed_series):
        """Too few observations in history -> default to normal."""
        cfg = CorrelationRegimeConfig(min_observations=10)
        det = CorrelationRegimeDetector(config=cfg)
        det.fit(mixed_series)
        # Only 5 observations, need 10
        for _ in range(5):
            det.update(0.5)
        assert det.predict() == REGIME_NORMAL_CORR

    def test_save_load_roundtrip(self, mixed_series, tmp_path):
        det = CorrelationRegimeDetector()
        det.fit(mixed_series)
        # Feed some history
        for v in [0.1, 0.2, 0.3, 0.4, 0.5]:
            det.update(v)

        path = tmp_path / "corr_regime.json"
        det.save(path)

        loaded = CorrelationRegimeDetector.load(path)
        assert loaded.fitted is True
        assert loaded.config.n_components == det.config.n_components
        assert loaded.config.window == det.config.window
        assert loaded.history == det.history
        assert loaded._state_order == det._state_order

    def test_save_load_predictions_match(self, mixed_series, tmp_path):
        """Saved and loaded model produce same predictions."""
        det = CorrelationRegimeDetector()
        det.fit(mixed_series)
        for _ in range(30):
            det.update(0.85)
        original_pred = det.predict()

        path = tmp_path / "corr_regime.json"
        det.save(path)
        loaded = CorrelationRegimeDetector.load(path)
        loaded_pred = loaded.predict()
        assert loaded_pred == original_pred

    def test_save_json_structure(self, mixed_series, tmp_path):
        """Saved JSON has expected top-level keys."""
        det = CorrelationRegimeDetector()
        det.fit(mixed_series)
        path = tmp_path / "corr_regime.json"
        det.save(path)

        data = json.loads(path.read_text())
        assert "config" in data
        assert "state_order" in data
        assert "history" in data
        assert "hmm" in data
        assert "means" in data["hmm"]
        assert "covars" in data["hmm"]
        assert "transmat" in data["hmm"]
        assert "startprob" in data["hmm"]

    def test_fit_insufficient_data_no_op(self):
        """Fewer observations than min_observations -> stays unfitted."""
        cfg = CorrelationRegimeConfig(min_observations=50)
        det = CorrelationRegimeDetector(config=cfg)
        series = np.array([0.3, 0.4, 0.5])
        det.fit(series)
        assert det.fitted is False

    def test_fit_on_constant_series(self):
        """Fitting on near-constant data should not crash."""
        det = CorrelationRegimeDetector()
        series = np.full(100, 0.5) + 1e-6 * np.random.RandomState(42).randn(100)
        det.fit(series)
        assert det.fitted is True


# ---------------------------------------------------------------------------
# Load without hmmlearn fallback
# ---------------------------------------------------------------------------
class TestLoadWithoutHmmlearn:
    def test_load_without_hmmlearn_graceful(self, tmp_path, monkeypatch):
        """When hmmlearn is missing, load returns unfitted detector with history."""
        hmmlearn = pytest.importorskip("hmmlearn")  # noqa: F841

        # First, create a valid saved model
        rng = np.random.RandomState(42)
        low = 0.1 + 0.02 * rng.randn(100)
        normal = 0.4 + 0.03 * rng.randn(100)
        high = 0.85 + 0.02 * rng.randn(100)
        series = np.concatenate([low, normal, high])

        det = CorrelationRegimeDetector()
        det.fit(series)
        det.update(0.3)
        det.update(0.7)

        path = tmp_path / "corr_regime.json"
        det.save(path)

        # Now patch the module-level flag to simulate hmmlearn being absent
        import sibyl.learning.correlation_regime as mod

        monkeypatch.setattr(mod, "_HAS_HMMLEARN", False)

        loaded = CorrelationRegimeDetector.load(path)
        assert loaded.fitted is False
        # History should still be restored
        assert loaded.history == [0.3, 0.7]
        # Predict returns normal since not fitted
        assert loaded.predict() == REGIME_NORMAL_CORR


class TestFitWithoutHmmlearn:
    def test_fit_without_hmmlearn_noop(self, monkeypatch):
        """When hmmlearn is not installed, fit() is a no-op."""
        import sibyl.learning.correlation_regime as mod

        monkeypatch.setattr(mod, "_HAS_HMMLEARN", False)

        det = CorrelationRegimeDetector()
        result = det.fit(np.array([0.3, 0.4, 0.5] * 20))
        assert result is det
        assert det.fitted is False
        assert det.predict() == REGIME_NORMAL_CORR


# ── VIX × COR quadrant classifier (Item 2.1) ─────────────────────────


from sibyl.learning.correlation_regime import (  # noqa: E402
    QUADRANT_CALM,
    QUADRANT_HERDING,
    QUADRANT_IDIO_STRESS,
    QUADRANT_PANIC,
    VixCorQuadrantConfig,
    classify_vix_cor_quadrant,
)


class TestVixCorQuadrant:
    def test_calm_low_vix_low_cor(self):
        assert classify_vix_cor_quadrant(15.0, 0.3) == QUADRANT_CALM

    def test_herding_low_vix_high_cor(self):
        assert classify_vix_cor_quadrant(15.0, 0.7) == QUADRANT_HERDING

    def test_idio_stress_high_vix_low_cor(self):
        assert classify_vix_cor_quadrant(30.0, 0.3) == QUADRANT_IDIO_STRESS

    def test_panic_high_vix_high_cor(self):
        assert classify_vix_cor_quadrant(30.0, 0.7) == QUADRANT_PANIC

    def test_boundary_vix_exact(self):
        """VIX exactly at threshold → high VIX."""
        assert classify_vix_cor_quadrant(20.0, 0.3) == QUADRANT_IDIO_STRESS

    def test_boundary_cor_exact(self):
        """COR exactly at threshold → high COR."""
        assert classify_vix_cor_quadrant(15.0, 0.5) == QUADRANT_HERDING

    def test_custom_config(self):
        cfg = VixCorQuadrantConfig(vix_threshold=25.0, cor_threshold=0.6)
        # VIX=22 < 25, COR=0.55 < 0.6 → calm
        assert classify_vix_cor_quadrant(22.0, 0.55, config=cfg) == QUADRANT_CALM

    def test_quadrant_constants(self):
        assert QUADRANT_CALM == 0
        assert QUADRANT_HERDING == 1
        assert QUADRANT_IDIO_STRESS == 2
        assert QUADRANT_PANIC == 3


# ============================================================
# Character Regime Detector (2D VIX × Correlation)
# ============================================================


class TestCharacterRegimeDetector:
    """Tests for VIX × Correlation character classification."""

    def _make_detector(self, **kwargs) -> CharacterRegimeDetector:
        cfg = CharacterRegimeConfig(**kwargs)
        return CharacterRegimeDetector(config=cfg)

    def test_calm_low_vix_low_cor(self):
        """Low VIX + low correlation → calm."""
        det = self._make_detector()
        # Seed with VIX history for percentile calculation
        for v in range(10, 40):
            det.update_vix(float(v))
        # VIX=12 (below P33), corr=low
        result = det.classify(vix=12.0, corr_regime=REGIME_LOW_CORR)
        assert result == CHARACTER_CALM

    def test_trending_low_vix_high_cor(self):
        """Low VIX + high correlation → trending."""
        det = self._make_detector()
        for v in range(10, 40):
            det.update_vix(float(v))
        result = det.classify(vix=12.0, corr_regime=REGIME_HIGH_CORR)
        assert result == CHARACTER_TRENDING

    def test_volatile_high_vix_low_cor(self):
        """High VIX + low correlation → volatile."""
        det = self._make_detector()
        for v in range(10, 40):
            det.update_vix(float(v))
        result = det.classify(vix=38.0, corr_regime=REGIME_LOW_CORR)
        assert result == CHARACTER_VOLATILE

    def test_crisis_high_vix_high_cor(self):
        """High VIX + high correlation → crisis."""
        det = self._make_detector()
        for v in range(10, 40):
            det.update_vix(float(v))
        result = det.classify(vix=38.0, corr_regime=REGIME_HIGH_CORR)
        assert result == CHARACTER_CRISIS

    def test_normal_vix_low_cor_is_calm(self):
        """Normal VIX + low correlation → calm."""
        det = self._make_detector()
        for v in range(10, 40):
            det.update_vix(float(v))
        # VIX=22 is around median
        result = det.classify(vix=22.0, corr_regime=REGIME_LOW_CORR)
        assert result == CHARACTER_CALM

    def test_normal_vix_high_cor_is_trending(self):
        """Normal VIX + high correlation → trending."""
        det = self._make_detector()
        for v in range(10, 40):
            det.update_vix(float(v))
        result = det.classify(vix=22.0, corr_regime=REGIME_HIGH_CORR)
        assert result == CHARACTER_TRENDING

    def test_vix_none_defaults(self):
        """VIX=None → calm for low cor, trending for high cor."""
        det = self._make_detector()
        assert det.classify(vix=None, corr_regime=REGIME_LOW_CORR) == CHARACTER_CALM
        assert det.classify(vix=None, corr_regime=REGIME_NORMAL_CORR) == CHARACTER_CALM
        assert det.classify(vix=None, corr_regime=REGIME_HIGH_CORR) == CHARACTER_TRENDING

    def test_insufficient_history_uses_fixed_thresholds(self):
        """With < 10 VIX observations, uses fixed thresholds."""
        det = self._make_detector()
        det.update_vix(20.0)  # Only 1 observation
        # VIX=10 < 15 → low, cor=low → calm
        assert det.classify(vix=10.0, corr_regime=REGIME_LOW_CORR) == CHARACTER_CALM
        # VIX=30 > 25 → high, cor=high → crisis
        assert det.classify(vix=30.0, corr_regime=REGIME_HIGH_CORR) == CHARACTER_CRISIS

    def test_multipliers(self):
        """get_multipliers returns correct (edge_mult, kelly_scale)."""
        det = self._make_detector(
            crisis_edge_mult=2.0,
            crisis_kelly_scale=0.2,
        )
        edge, kelly = det.get_multipliers(CHARACTER_CRISIS)
        assert edge == 2.0
        assert kelly == 0.2
        # Unknown character returns (1.0, 1.0)
        edge, kelly = det.get_multipliers("unknown")
        assert edge == 1.0
        assert kelly == 1.0

    def test_character_constants(self):
        """Character string constants are correct."""
        assert CHARACTER_CALM == "calm"
        assert CHARACTER_TRENDING == "trending"
        assert CHARACTER_VOLATILE == "volatile"
        assert CHARACTER_CRISIS == "crisis"

    @pytest.mark.parametrize(
        "vix,corr,expected",
        [
            (12.0, REGIME_LOW_CORR, CHARACTER_CALM),
            (12.0, REGIME_NORMAL_CORR, CHARACTER_CALM),
            (12.0, REGIME_HIGH_CORR, CHARACTER_TRENDING),
            (22.0, REGIME_HIGH_CORR, CHARACTER_TRENDING),
            (38.0, REGIME_LOW_CORR, CHARACTER_VOLATILE),
            (38.0, REGIME_NORMAL_CORR, CHARACTER_VOLATILE),
            (38.0, REGIME_HIGH_CORR, CHARACTER_CRISIS),
        ],
    )
    def test_all_character_combinations(self, vix, corr, expected):
        """Parametrized test across VIX×COR combinations."""
        det = self._make_detector()
        for v in range(10, 40):
            det.update_vix(float(v))
        result = det.classify(vix=vix, corr_regime=corr)
        assert result == expected

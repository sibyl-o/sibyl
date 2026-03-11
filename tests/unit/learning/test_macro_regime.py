"""Tests for MacroRegimeDetector — GMM 4-state macro regime detection."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.learning.macro_regime import MacroRegimeConfig, MacroRegimeDetector


def _make_4cluster_data(n_per_cluster: int = 100) -> np.ndarray:
    """Generate synthetic 4-cluster data with known HY spread ordering.

    Cluster 0 (growth):     HY~200, low VIX
    Cluster 1 (inflation):  HY~350, moderate VIX
    Cluster 2 (precarious): HY~500, elevated VIX
    Cluster 3 (crisis):     HY~800, high VIX
    """
    rng = np.random.RandomState(42)
    clusters = []

    # [hy_oas, breakeven, yield_slope, vix, gdp, sb_corr]
    centers = [
        [200, 2.0, 1.5, 14, 3.0, 0.1],
        [350, 3.0, 0.5, 20, 1.5, 0.3],
        [500, 2.5, -0.5, 28, 0.0, 0.5],
        [800, 2.0, -1.5, 40, -2.0, 0.8],
    ]
    for center in centers:
        noise = rng.normal(0, [30, 0.3, 0.3, 3, 0.5, 0.1], (n_per_cluster, 6))
        clusters.append(np.array(center) + noise)

    data = np.vstack(clusters)
    # Shuffle
    rng.shuffle(data)
    return data


class TestFit:
    def test_fit_on_synthetic_data(self) -> None:
        detector = MacroRegimeDetector()
        data = _make_4cluster_data()
        detector.fit(data)
        assert detector.fitted

    def test_insufficient_data_not_fitted(self) -> None:
        detector = MacroRegimeDetector()
        data = np.random.randn(10, 6)  # < 60 observations
        detector.fit(data)
        assert not detector.fitted

    def test_state_ordering_by_hy_spread(self) -> None:
        """States should be ordered: growth (lowest HY) → crisis (highest HY)."""
        detector = MacroRegimeDetector()
        data = _make_4cluster_data(200)
        detector.fit(data)
        assert detector.fitted

        # Mean HY spread should increase with state index
        means = detector._model.means_
        ordered_hy = [means[s, 0] for s in detector._state_order]
        for i in range(len(ordered_hy) - 1):
            assert ordered_hy[i] < ordered_hy[i + 1], (
                f"State {i} HY={ordered_hy[i]:.0f} not < "
                f"state {i+1} HY={ordered_hy[i+1]:.0f}"
            )


class TestPredict:
    def test_predict_growth(self) -> None:
        detector = MacroRegimeDetector()
        data = _make_4cluster_data(200)
        detector.fit(data)

        # Low-spread, low-VIX observation → should be growth (0)
        growth_obs = np.array([200, 2.0, 1.5, 14, 3.0, 0.1])
        result = detector.predict(growth_obs)
        assert result is not None
        assert result["macro_regime"] == 0.0  # growth

    def test_predict_crisis(self) -> None:
        detector = MacroRegimeDetector()
        data = _make_4cluster_data(200)
        detector.fit(data)

        crisis_obs = np.array([800, 2.0, -1.5, 40, -2.0, 0.8])
        result = detector.predict(crisis_obs)
        assert result is not None
        assert result["macro_regime"] == 3.0  # crisis

    def test_predict_not_fitted_returns_none(self) -> None:
        detector = MacroRegimeDetector()
        result = detector.predict(np.zeros(6))
        assert result is None

    def test_predict_returns_prob(self) -> None:
        detector = MacroRegimeDetector()
        data = _make_4cluster_data(200)
        detector.fit(data)
        result = detector.predict(np.array([200, 2.0, 1.5, 14, 3.0, 0.1]))
        assert result is not None
        assert 0.0 <= result["macro_regime_prob"] <= 1.0


class TestBuildFeatures:
    def test_returns_none_without_macro(self) -> None:
        result = MacroRegimeDetector.build_features_from_macro(None, None)
        assert result is None

    def test_returns_none_without_required_series(self) -> None:
        # Empty macro dict → no HY or VIX → None
        result = MacroRegimeDetector.build_features_from_macro({}, None)
        assert result is None


class TestPersistence:
    def test_save_load_roundtrip(self, tmp_path: Path) -> None:
        detector = MacroRegimeDetector()
        data = _make_4cluster_data(200)
        detector.fit(data)

        path = tmp_path / "macro_regime.json"
        detector.save(str(path))
        assert path.exists()

        loaded = MacroRegimeDetector.load(str(path))
        assert loaded.fitted

        # Same prediction on same data
        obs = np.array([200, 2.0, 1.5, 14, 3.0, 0.1])
        orig = detector.predict(obs)
        restored = loaded.predict(obs)
        assert orig is not None and restored is not None
        assert orig["macro_regime"] == restored["macro_regime"]

    def test_save_not_fitted_raises(self) -> None:
        detector = MacroRegimeDetector()
        with pytest.raises(ValueError, match="not fitted"):
            detector.save("/tmp/nope.json")


class TestConfig:
    def test_defaults(self) -> None:
        cfg = MacroRegimeConfig()
        assert cfg.n_components == 4
        assert cfg.min_observations == 60
        assert cfg.random_state == 42

    def test_frozen(self) -> None:
        cfg = MacroRegimeConfig()
        with pytest.raises(AttributeError):
            cfg.n_components = 3  # type: ignore[misc]

    def test_custom_config(self) -> None:
        cfg = MacroRegimeConfig(n_components=3, min_observations=30)
        detector = MacroRegimeDetector(config=cfg)
        assert detector.config.n_components == 3

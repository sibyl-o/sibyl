"""Tests for Conditional Parameter Optimization (CPO)."""

from __future__ import annotations

import tempfile

import numpy as np
import pytest

from sibyl.trading.cpo import CPO, CPOConfig, CPOPrediction


class TestCPOUnfitted:
    """Unfitted CPO returns defaults."""

    def test_unfitted_returns_defaults(self):
        cpo = CPO()
        pred = cpo.predict({"vix": 20.0})
        assert pred.min_edge_cents == 8.0
        assert pred.kelly_cap == 0.25
        assert pred.confidence == 0.0
        assert pred.features_used == 0

    def test_unfitted_ignores_features(self):
        cpo = CPO()
        pred = cpo.predict({"vix": 20.0, "dxy": 104.0, "yield_10y": 4.5})
        assert pred.features_used == 0


class TestCPOFitted:
    """Fitted CPO produces bounded predictions."""

    @pytest.fixture()
    def fitted_cpo(self):
        rng = np.random.RandomState(42)
        n = 100
        X = rng.randn(n, 7).astype(np.float32)
        edge_targets = 5.0 + 2.0 * X[:, 0]
        kelly_targets = 0.20 + 0.05 * X[:, 1]
        cpo = CPO()
        cpo.fit(X, edge_targets, kelly_targets)
        return cpo

    def test_fitted_returns_prediction(self, fitted_cpo):
        snapshot = {
            "vix": 0.5,
            "vix_change_7d": -0.1,
            "dxy": 0.2,
            "yield_10y": 0.3,
            "yield_2y": 0.1,
            "hy_spread": -0.2,
            "move_index": 0.0,
        }
        pred = fitted_cpo.predict(snapshot)
        assert isinstance(pred, CPOPrediction)
        assert pred.confidence > 0.0
        assert pred.features_used == 7

    def test_bounds_clamping(self, fitted_cpo):
        snapshot = {f: 100.0 for f in fitted_cpo.config.macro_features}
        pred = fitted_cpo.predict(snapshot)
        lo_e, hi_e = fitted_cpo.config.min_edge_bounds
        lo_k, hi_k = fitted_cpo.config.kelly_cap_bounds
        assert lo_e <= pred.min_edge_cents <= hi_e
        assert lo_k <= pred.kelly_cap <= hi_k

    def test_confidence_scales_with_features(self, fitted_cpo):
        full = {f: 0.0 for f in fitted_cpo.config.macro_features}
        pred_full = fitted_cpo.predict(full)
        assert pred_full.confidence == 1.0

        partial = {"vix": 0.0, "dxy": 0.0, "yield_10y": 0.0}
        pred_partial = fitted_cpo.predict(partial)
        assert pred_partial.confidence == pytest.approx(3 / 7, abs=0.01)
        assert pred_partial.features_used == 3

    def test_save_load_roundtrip(self, fitted_cpo):
        with tempfile.TemporaryDirectory() as tmpdir:
            fitted_cpo.save(tmpdir)
            loaded = CPO.from_model(tmpdir)
            assert loaded._fitted is True

            snapshot = {f: 0.0 for f in fitted_cpo.config.macro_features}
            pred_orig = fitted_cpo.predict(snapshot)
            pred_loaded = loaded.predict(snapshot)
            assert pred_orig.min_edge_cents == pytest.approx(
                pred_loaded.min_edge_cents,
                abs=0.01,
            )
            assert pred_orig.kelly_cap == pytest.approx(
                pred_loaded.kelly_cap,
                abs=0.001,
            )


class TestCPOConfig:
    """Config customization."""

    def test_custom_defaults(self):
        config = CPOConfig(default_min_edge=10.0, default_kelly_cap=0.15)
        cpo = CPO(config)
        pred = cpo.predict({})
        assert pred.min_edge_cents == 10.0
        assert pred.kelly_cap == 0.15

    def test_custom_bounds(self):
        config = CPOConfig(
            min_edge_bounds=(5.0, 10.0),
            kelly_cap_bounds=(0.10, 0.30),
        )
        rng = np.random.RandomState(42)
        X = rng.randn(50, 7).astype(np.float32)
        cpo = CPO(config)
        cpo.fit(X, np.full(50, 20.0), np.full(50, 0.50))
        pred = cpo.predict({f: 0.0 for f in config.macro_features})
        assert pred.min_edge_cents <= 10.0
        assert pred.kelly_cap <= 0.30

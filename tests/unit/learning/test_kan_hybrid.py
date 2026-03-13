"""Tests for KAN-XGBoost hybrid prediction model."""

from __future__ import annotations

import numpy as np
import pytest

torch = pytest.importorskip("torch")

from sibyl.learning.kan_hybrid import (  # noqa: E402
    KANHybridConfig,
    KANHybridModel,
    _KANLayer,
    _KANNetwork,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_data(
    n: int = 200,
    n_features: int = 5,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray]:
    """Generate binary classification data with a learnable signal."""
    rng = np.random.default_rng(seed)
    X = rng.standard_normal((n, n_features))
    # Label based on a nonlinear function of first 2 features
    score = np.sin(X[:, 0]) + X[:, 1] ** 2 - 0.5
    y = (score > 0).astype(np.float64)
    return X, y


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestKANHybridConfig:
    def test_defaults(self) -> None:
        cfg = KANHybridConfig()
        assert cfg.kan_hidden_dims == (32, 16)
        assert cfg.n_spline_knots == 8
        assert cfg.spline_order == 3
        assert cfg.xgb_n_estimators == 100
        assert cfg.xgb_max_depth == 4
        assert cfg.blend_weight == 0.5
        assert cfg.learning_rate == 1e-3
        assert cfg.n_epochs == 50
        assert cfg.dropout == 0.1
        assert cfg.seed == 42

    def test_frozen(self) -> None:
        cfg = KANHybridConfig()
        with pytest.raises(AttributeError):
            cfg.blend_weight = 0.9  # type: ignore[misc]

    def test_custom(self) -> None:
        cfg = KANHybridConfig(
            kan_hidden_dims=(64, 32, 16),
            n_spline_knots=12,
            blend_weight=0.8,
        )
        assert cfg.kan_hidden_dims == (64, 32, 16)
        assert cfg.n_spline_knots == 12
        assert cfg.blend_weight == 0.8


# ---------------------------------------------------------------------------
# KAN Layer
# ---------------------------------------------------------------------------


class TestKANLayer:
    def test_output_shape(self) -> None:
        layer = _KANLayer(in_features=5, out_features=8, n_knots=6, spline_order=3)
        x = torch.randn(4, 5)
        out = layer(x)
        assert out.shape == (4, 8)

    def test_single_sample(self) -> None:
        layer = _KANLayer(in_features=3, out_features=2, n_knots=4, spline_order=2)
        x = torch.randn(1, 3)
        out = layer(x)
        assert out.shape == (1, 2)

    def test_gradient_flows(self) -> None:
        layer = _KANLayer(in_features=4, out_features=4, n_knots=5, spline_order=3)
        x = torch.randn(8, 4, requires_grad=True)
        out = layer(x).sum()
        out.backward()
        assert x.grad is not None
        assert layer.spline_weight.grad is not None

    def test_b_spline_basis_shape(self) -> None:
        layer = _KANLayer(in_features=3, out_features=2, n_knots=6, spline_order=3)
        x = torch.randn(4, 3)
        bases = layer._b_spline_basis(x)
        # n_bases = n_knots + spline_order = 6 + 3 = 9
        assert bases.shape == (4, 3, 9)

    def test_clamped_input(self) -> None:
        """Inputs outside [-1, 1] should be clamped, not crash."""
        layer = _KANLayer(in_features=2, out_features=2, n_knots=4, spline_order=3)
        x = torch.tensor([[5.0, -5.0]])
        out = layer(x)
        assert out.shape == (1, 2)
        assert torch.isfinite(out).all()


# ---------------------------------------------------------------------------
# KAN Network
# ---------------------------------------------------------------------------


class TestKANNetwork:
    def test_output_shape(self) -> None:
        net = _KANNetwork(input_dim=5, hidden_dims=(16, 8), n_knots=6, spline_order=3)
        x = torch.randn(10, 5)
        out = net(x)
        assert out.shape == (10, 1)

    def test_output_range(self) -> None:
        """Sigmoid head ensures output in (0, 1)."""
        net = _KANNetwork(input_dim=4, hidden_dims=(8,), n_knots=4, spline_order=2)
        x = torch.randn(20, 4)
        out = net(x)
        assert (out >= 0.0).all() and (out <= 1.0).all()


# ---------------------------------------------------------------------------
# KANHybridModel
# ---------------------------------------------------------------------------


class TestKANHybridModel:
    def test_fit_and_predict(self) -> None:
        """Basic fit/predict cycle produces valid probabilities."""
        X, y = _make_data(n=100, n_features=4, seed=0)
        cfg = KANHybridConfig(
            kan_hidden_dims=(8,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=5,
            seed=0,
        )
        model = KANHybridModel(cfg)
        history = model.fit(X, y)

        assert "kan_loss" in history
        assert len(history["kan_loss"]) == 5

        proba = model.predict_proba(X)
        assert proba.shape == (100,)
        assert np.all(proba >= 0.0) and np.all(proba <= 1.0)

    def test_predict_before_fit_raises(self) -> None:
        model = KANHybridModel()
        with pytest.raises(RuntimeError, match="has not been trained"):
            model.predict_proba(np.zeros((5, 3)))

    def test_blend_weight_one_pure_kan(self) -> None:
        """blend_weight=1.0 should give pure KAN predictions."""
        X, y = _make_data(n=80, n_features=3, seed=1)
        cfg = KANHybridConfig(
            kan_hidden_dims=(8,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=5,
            blend_weight=1.0,
            seed=1,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)

        proba = model.predict_proba(X)
        # With blend=1.0: result = 1.0 * kan + 0.0 * xgb = kan
        kan_only = model._predict_kan(X)
        np.testing.assert_allclose(proba, kan_only, atol=1e-6)

    def test_blend_weight_zero_pure_xgb(self) -> None:
        """blend_weight=0.0 should give pure XGB-corrected predictions."""
        X, y = _make_data(n=80, n_features=3, seed=2)
        cfg = KANHybridConfig(
            kan_hidden_dims=(8,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=5,
            blend_weight=0.0,
            seed=2,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)

        proba = model.predict_proba(X)
        # With blend=0.0: result = clip(kan + xgb_residual)
        kan_preds = model._predict_kan(X)
        xgb_resid = model._xgb.predict(X)
        expected = np.clip(kan_preds + xgb_resid, 0.0, 1.0)
        np.testing.assert_allclose(proba, expected, atol=1e-6)

    def test_xgb_residual_improves(self) -> None:
        """Adding XGB residuals should not be worse than KAN alone on training data."""
        X, y = _make_data(n=200, n_features=5, seed=3)
        cfg = KANHybridConfig(
            kan_hidden_dims=(16,),
            n_spline_knots=6,
            xgb_n_estimators=50,
            n_epochs=20,
            blend_weight=0.5,
            seed=3,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)

        kan_preds = model._predict_kan(X)
        hybrid_preds = model.predict_proba(X)

        kan_brier = float(np.mean((kan_preds - y) ** 2))
        hybrid_brier = float(np.mean((hybrid_preds - y) ** 2))

        # Hybrid should be at least as good on training data
        assert hybrid_brier <= kan_brier + 0.05, (
            f"Hybrid Brier {hybrid_brier:.4f} should be <= KAN {kan_brier:.4f} + margin"
        )

    def test_single_feature(self) -> None:
        """Works with a single input feature."""
        rng = np.random.default_rng(10)
        X = rng.standard_normal((60, 1))
        y = (X[:, 0] > 0).astype(np.float64)

        cfg = KANHybridConfig(
            kan_hidden_dims=(4,),
            n_spline_knots=3,
            xgb_n_estimators=5,
            n_epochs=3,
            seed=10,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)
        proba = model.predict_proba(X)
        assert proba.shape == (60,)
        assert np.all(np.isfinite(proba))

    def test_very_small_dataset(self) -> None:
        """Doesn't crash on a tiny dataset."""
        X = np.array([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]])
        y = np.array([0.0, 1.0, 0.0])

        cfg = KANHybridConfig(
            kan_hidden_dims=(4,),
            n_spline_knots=3,
            xgb_n_estimators=5,
            n_epochs=2,
            seed=99,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)
        proba = model.predict_proba(X)
        assert proba.shape == (3,)
        assert np.all(proba >= 0.0) and np.all(proba <= 1.0)

    def test_deterministic_with_seed(self) -> None:
        """Same seed produces identical predictions."""
        X, y = _make_data(n=50, n_features=3, seed=7)
        cfg = KANHybridConfig(
            kan_hidden_dims=(8,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=5,
            seed=77,
        )

        m1 = KANHybridModel(cfg)
        m1.fit(X, y)
        p1 = m1.predict_proba(X)

        m2 = KANHybridModel(cfg)
        m2.fit(X, y)
        p2 = m2.predict_proba(X)

        np.testing.assert_allclose(p1, p2, atol=1e-5)

    def test_nan_inputs_handled(self) -> None:
        """NaN inputs are replaced with 0 (torch.nan_to_num)."""
        X, y = _make_data(n=50, n_features=3, seed=8)
        X[0, 0] = np.nan
        X[5, 2] = np.nan

        cfg = KANHybridConfig(
            kan_hidden_dims=(8,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=3,
            seed=8,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)
        proba = model.predict_proba(X)
        assert np.all(np.isfinite(proba))

    def test_loss_decreases(self) -> None:
        """KAN training loss should generally decrease over epochs."""
        X, y = _make_data(n=150, n_features=4, seed=9)
        cfg = KANHybridConfig(
            kan_hidden_dims=(16, 8),
            n_spline_knots=6,
            n_epochs=30,
            learning_rate=5e-3,
            seed=9,
        )
        model = KANHybridModel(cfg)
        history = model.fit(X, y)

        losses = history["kan_loss"]
        # First loss should be > last loss (may not be strictly monotone)
        assert losses[0] > losses[-1], (
            f"Loss did not decrease: first={losses[0]:.4f}, last={losses[-1]:.4f}"
        )

    def test_save_load_roundtrip(self, tmp_path: object) -> None:
        """Save, load, predict: predictions should match exactly."""
        from pathlib import Path

        X, y = _make_data(n=80, n_features=4, seed=11)
        cfg = KANHybridConfig(
            kan_hidden_dims=(8, 4),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=5,
            blend_weight=0.6,
            seed=11,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)
        preds_before = model.predict_proba(X)

        save_dir = Path(str(tmp_path)) / "kan_hybrid"
        model.save(save_dir)

        loaded = KANHybridModel.load(save_dir)
        preds_after = loaded.predict_proba(X)

        np.testing.assert_allclose(preds_before, preds_after, atol=1e-6)
        assert loaded.config.blend_weight == 0.6
        assert loaded.config.kan_hidden_dims == (8, 4)

    def test_save_before_fit_raises(self) -> None:
        from pathlib import Path

        model = KANHybridModel()
        with pytest.raises(RuntimeError, match="Must call fit"):
            model.save(Path("/tmp/test_save_no_fit"))

    def test_load_preserves_config(self, tmp_path: object) -> None:
        """Loaded model retains all config fields."""
        from pathlib import Path

        X, y = _make_data(n=40, n_features=3, seed=12)
        cfg = KANHybridConfig(
            kan_hidden_dims=(16, 8),
            n_spline_knots=10,
            spline_order=2,
            xgb_n_estimators=20,
            xgb_max_depth=3,
            blend_weight=0.7,
            learning_rate=2e-3,
            n_epochs=3,
            dropout=0.2,
            seed=55,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)

        save_dir = Path(str(tmp_path)) / "cfg_test"
        model.save(save_dir)
        loaded = KANHybridModel.load(save_dir)

        assert loaded.config == cfg

    def test_fit_returns_history(self) -> None:
        X, y = _make_data(n=40, n_features=2, seed=13)
        cfg = KANHybridConfig(
            kan_hidden_dims=(4,),
            n_spline_knots=3,
            xgb_n_estimators=5,
            n_epochs=7,
            seed=13,
        )
        model = KANHybridModel(cfg)
        history = model.fit(X, y)
        assert isinstance(history, dict)
        assert "kan_loss" in history
        assert len(history["kan_loss"]) == 7
        assert all(isinstance(v, float) for v in history["kan_loss"])

    def test_blend_mid_range(self) -> None:
        """Default blend=0.5 produces a mix of KAN and XGB predictions."""
        X, y = _make_data(n=80, n_features=3, seed=14)
        cfg = KANHybridConfig(
            kan_hidden_dims=(8,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=5,
            blend_weight=0.5,
            seed=14,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)

        hybrid = model.predict_proba(X)
        kan_only = model._predict_kan(X)

        # Hybrid should differ from pure KAN (XGB contributes)
        assert not np.allclose(hybrid, kan_only, atol=1e-4), (
            "With blend=0.5, hybrid should differ from pure KAN"
        )

    def test_many_features(self) -> None:
        """Works with a high-dimensional input."""
        rng = np.random.default_rng(15)
        X = rng.standard_normal((100, 50))
        y = rng.integers(0, 2, size=100).astype(np.float64)

        cfg = KANHybridConfig(
            kan_hidden_dims=(16,),
            n_spline_knots=4,
            xgb_n_estimators=10,
            n_epochs=3,
            seed=15,
        )
        model = KANHybridModel(cfg)
        model.fit(X, y)
        proba = model.predict_proba(X)
        assert proba.shape == (100,)
        assert np.all(proba >= 0.0) and np.all(proba <= 1.0)

"""Tests for ChronosLiteModel (Tokenized-OHLCV Transformer)."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

try:
    import torch  # noqa: F401

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

pytestmark = pytest.mark.skipif(not HAS_TORCH, reason="torch not installed")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_ohlcv_df(n: int = 200) -> pd.DataFrame:
    """Synthetic OHLCV DataFrame with realistic structure."""
    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.standard_normal(n) * 0.5)
    return pd.DataFrame(
        {
            "open": close + rng.standard_normal(n) * 0.2,
            "high": close + np.abs(rng.standard_normal(n)) * 0.5,
            "low": close - np.abs(rng.standard_normal(n)) * 0.5,
            "close": close,
            "volume": np.abs(rng.standard_normal(n) * 1e6) + 1e4,
        }
    )


def _make_labels_df(n: int = 200) -> pd.DataFrame:
    """Binary labels correlated loosely with row index."""
    rng = np.random.default_rng(42)
    return pd.DataFrame({"label": rng.integers(0, 2, size=n)})


# ---------------------------------------------------------------------------
# TestChronosLiteModel
# ---------------------------------------------------------------------------


class TestChronosLiteModel:
    """Tests for the ChronosLite model forward pass, save/load, prediction."""

    def test_init_default(self):
        """Default config: lookback=64, n_channels=5, d_model=64, not fitted."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel()
        assert model.lookback == 64
        assert model.n_channels == 5
        assert model.d_model == 64
        assert not model.is_fitted

    def test_init_custom(self):
        """Custom parameters should pass through."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(
            lookback=32,
            n_channels=3,
            d_model=32,
            n_heads=2,
            n_layers=1,
            dim_ff=64,
            dropout=0.2,
        )
        assert model.lookback == 32
        assert model.n_channels == 3
        assert model.d_model == 32
        assert model.n_heads == 2
        assert model.n_layers == 1
        assert model.dim_ff == 64
        assert model.dropout == 0.2

    def test_forward_shape(self):
        """(4, 64, 5) input -> (4,) probs all in [0, 1]."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(lookback=64, n_channels=5, d_model=32, n_heads=2)
        model._fitted = True

        X = np.random.randn(4, 64, 5).astype(np.float32)
        probs = model.predict_proba(X)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)
        assert np.all((probs >= 0) & (probs <= 1))

    def test_predict_single(self):
        """(64, 5) -> float in [0, 1]."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(lookback=64, n_channels=5, d_model=32, n_heads=2)
        model._fitted = True

        X = np.random.randn(64, 5).astype(np.float32)
        prob = model.predict_single(X)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_predict_single_2d_batch(self):
        """(1, 64, 5) should also work via predict_single wrapping predict_proba."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(lookback=64, n_channels=5, d_model=32, n_heads=2)
        model._fitted = True

        X = np.random.randn(1, 64, 5).astype(np.float32)
        probs = model.predict_proba(X)
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (1,)
        assert 0 <= probs[0] <= 1

    def test_save_load_roundtrip(self, tmp_path):
        """Save -> load -> same predictions (atol=1e-5)."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(
            lookback=16,
            n_channels=5,
            d_model=32,
            n_heads=2,
            n_layers=1,
        )
        model._fitted = True

        save_path = str(tmp_path / "chronos")
        model.save(save_path)

        loaded = ChronosLiteModel.load(save_path)
        assert loaded.lookback == 16
        assert loaded.n_channels == 5
        assert loaded.d_model == 32
        assert loaded.is_fitted

        # Predictions should match
        rng = np.random.default_rng(99)
        X = rng.standard_normal((3, 16, 5)).astype(np.float32)
        probs_orig = model.predict_proba(X)
        probs_loaded = loaded.predict_proba(X)
        np.testing.assert_allclose(probs_orig, probs_loaded, atol=1e-5)

    def test_save_creates_config_json(self, tmp_path):
        """config.json + chronos_lite.pt should exist after save."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(lookback=16, n_channels=5, d_model=32, n_heads=2)
        save_path = tmp_path / "chronos"
        model.save(str(save_path))

        assert (save_path / "config.json").exists()
        assert (save_path / "chronos_lite.pt").exists()

        config = json.loads((save_path / "config.json").read_text())
        assert config["lookback"] == 16
        assert config["n_channels"] == 5
        assert config["d_model"] == 32

    def test_nan_input_does_not_crash(self):
        """NaN input -> valid shape output (no NaN in result)."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel(lookback=16, n_channels=5, d_model=32, n_heads=2)
        model._fitted = True

        X = np.random.randn(3, 16, 5).astype(np.float32)
        X[0, 5, 2] = np.nan
        X[1, 10, :] = np.nan
        X[2, :, 4] = np.nan

        probs = model.predict_proba(X)
        assert probs.shape == (3,)
        assert np.all(np.isfinite(probs))

    def test_param_count(self):
        """Default config should have 50K < params < 200K."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel()  # default: d_model=64, n_heads=4, n_layers=2
        total = sum(p.numel() for p in model._net.parameters())
        assert 50_000 < total < 200_000, f"param count {total} outside [50K, 200K]"

    def test_not_fitted_flag(self):
        """Initially False; predict_proba should raise RuntimeError."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        model = ChronosLiteModel()
        assert not model.is_fitted

        X = np.random.randn(2, 64, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_load_nonexistent_raises(self, tmp_path):
        """Loading from a nonexistent path should raise FileNotFoundError or OSError."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        with pytest.raises((FileNotFoundError, OSError)):
            ChronosLiteModel.load(str(tmp_path / "nonexistent"))

    def test_different_architectures(self):
        """Model should work with various d_model/n_heads combinations."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel

        for d_model, n_heads in [(16, 2), (32, 4), (64, 8)]:
            model = ChronosLiteModel(
                lookback=16,
                n_channels=5,
                d_model=d_model,
                n_heads=n_heads,
                n_layers=1,
            )
            model._fitted = True
            X = np.random.randn(2, 16, 5).astype(np.float32)
            probs = model.predict_proba(X)
            assert probs.shape == (2,)
            assert np.all((probs >= 0) & (probs <= 1))


# ---------------------------------------------------------------------------
# TestChronosLiteConfig
# ---------------------------------------------------------------------------


class TestChronosLiteConfig:
    """Tests for ChronosLiteConfig dataclass."""

    def test_to_dict(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteConfig

        cfg = ChronosLiteConfig(lookback=32, d_model=128)
        d = cfg.to_dict()
        assert d["lookback"] == 32
        assert d["d_model"] == 128
        assert d["n_channels"] == 5  # default

    def test_from_dict(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteConfig

        d = {"lookback": 32, "d_model": 128, "n_heads": 8}
        cfg = ChronosLiteConfig.from_dict(d)
        assert cfg.lookback == 32
        assert cfg.d_model == 128
        assert cfg.n_heads == 8

    def test_from_dict_ignores_extra_keys(self):
        from sibyl.domains.crypto.chronos_lite import ChronosLiteConfig

        d = {"lookback": 32, "extra_key": "ignored", "another": 42}
        cfg = ChronosLiteConfig.from_dict(d)
        assert cfg.lookback == 32
        assert cfg.d_model == 64  # default


# ---------------------------------------------------------------------------
# TestChronosLiteTrainer
# ---------------------------------------------------------------------------


class TestChronosLiteTrainer:
    """Tests for ChronosLiteTrainer training pipeline."""

    def test_build_ohlcv_returns(self):
        """(100 rows) -> (99, 5) return matrix, no inf."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(100)
        returns = ChronosLiteTrainer._build_ohlcv_returns(ohlcv)

        assert returns.shape == (99, 5)
        assert returns.dtype == np.float32
        assert np.all(np.isfinite(returns))

    def test_build_ohlcv_returns_zero_volume(self):
        """Volume with zeros should not produce inf."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(50)
        ohlcv.loc[10:15, "volume"] = 0.0
        returns = ChronosLiteTrainer._build_ohlcv_returns(ohlcv)

        assert np.all(np.isfinite(returns))

    def test_build_sequences(self):
        """(200 rows OHLCV, lookback=64) -> correct shapes, labels in {0, 1}."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(200)
        labels = _make_labels_df(200)

        returns = ChronosLiteTrainer._build_ohlcv_returns(ohlcv)
        X, y = ChronosLiteTrainer._build_sequences(returns, labels, lookback=64)

        # 199 returns, lookback=64 -> up to 135 sequences
        # But labels_df has 200 rows, min(199, 200)=199, so 199-64 = 135
        assert X.shape == (135, 64, 5)
        assert y.shape == (135,)
        assert set(np.unique(y)).issubset({0.0, 1.0})

    def test_train_returns_model(self):
        """Small config -> fitted model."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(300)
        labels = _make_labels_df(300)

        trainer = ChronosLiteTrainer()
        model = trainer.train(
            ohlcv_df=ohlcv,
            labels_df=labels,
            lookback=16,
            d_model=16,
            n_heads=2,
            n_layers=1,
            dim_ff=32,
            n_epochs=2,
            patience=2,
            batch_size=32,
        )
        assert model is not None
        assert model.is_fitted
        assert model.lookback == 16
        assert model.n_channels == 5

        # Predictions should work
        X = np.random.randn(3, 16, 5).astype(np.float32)
        probs = model.predict_proba(X)
        assert probs.shape == (3,)
        assert np.all((probs >= 0) & (probs <= 1))

    def test_train_saves_model(self, tmp_path):
        """output_dir -> config.json + chronos_lite.pt."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(300)
        labels = _make_labels_df(300)

        out_dir = str(tmp_path / "chronos_out")
        trainer = ChronosLiteTrainer()
        model = trainer.train(
            ohlcv_df=ohlcv,
            labels_df=labels,
            lookback=16,
            d_model=16,
            n_heads=2,
            n_layers=1,
            dim_ff=32,
            n_epochs=2,
            batch_size=32,
            output_dir=out_dir,
        )
        assert model is not None

        from pathlib import Path

        out_path = Path(out_dir)
        assert (out_path / "config.json").exists()
        assert (out_path / "chronos_lite.pt").exists()

    def test_train_too_few_samples(self):
        """10 rows -> returns None (insufficient data)."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(10)
        labels = _make_labels_df(10)

        trainer = ChronosLiteTrainer()
        model = trainer.train(
            ohlcv_df=ohlcv,
            labels_df=labels,
            lookback=64,
            d_model=16,
            n_heads=2,
            n_layers=1,
            n_epochs=2,
            batch_size=32,
        )
        assert model is None

    def test_val_split(self):
        """500 rows -> model trains successfully with val split."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(500)
        labels = _make_labels_df(500)

        trainer = ChronosLiteTrainer()
        model = trainer.train(
            ohlcv_df=ohlcv,
            labels_df=labels,
            lookback=16,
            d_model=16,
            n_heads=2,
            n_layers=1,
            dim_ff=32,
            n_epochs=3,
            patience=2,
            batch_size=32,
            val_frac=0.2,
        )
        assert model is not None
        assert model.is_fitted

    def test_train_early_stopping(self):
        """Training should stop early if val loss doesn't improve."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteTrainer

        ohlcv = _make_ohlcv_df(300)
        labels = _make_labels_df(300)

        trainer = ChronosLiteTrainer()
        model = trainer.train(
            ohlcv_df=ohlcv,
            labels_df=labels,
            lookback=16,
            d_model=16,
            n_heads=2,
            n_layers=1,
            dim_ff=32,
            n_epochs=100,
            patience=2,
            batch_size=32,
        )
        assert model is not None
        assert model.is_fitted


class TestChronosLiteTrainerIntegration:
    """Test ChronosLite wiring in CryptoModelTrainer."""

    def test_trainer_has_use_chronos_param(self):
        """CryptoModelTrainer.train() accepts use_chronos kwarg."""
        import inspect

        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        sig = inspect.signature(CryptoModelTrainer.train)
        assert "use_chronos" in sig.parameters


class TestChronosLiteModelIntegration:
    """Test ChronosLite loading in CryptoPredictionModel."""

    def test_model_has_chronos_attribute(self):
        from sibyl.domains.crypto.model import CryptoPredictionModel

        m = CryptoPredictionModel(model_dir=None)
        assert hasattr(m, "_chronos_expert")

    def test_chronos_expert_loaded_from_dir(self, tmp_path):
        """If chronos_lite/config.json exists, expert is loaded."""
        from sibyl.domains.crypto.chronos_lite import ChronosLiteModel
        from sibyl.domains.crypto.model import CryptoPredictionModel

        # Create a saved ChronosLite model
        model = ChronosLiteModel(lookback=32, d_model=16, n_heads=2, n_layers=1)
        model._fitted = True
        chronos_dir = tmp_path / "chronos_lite"
        model.save(str(chronos_dir))

        # Create minimal model dir structure with dummy XGBoost model
        (tmp_path / "features.json").write_text(json.dumps(["f1", "f2"]))

        import xgboost as xgb

        dummy_xgb = xgb.XGBClassifier(n_estimators=1, max_depth=1)
        dummy_xgb.fit(np.array([[1, 2], [3, 4]]), np.array([0, 1]))
        dummy_xgb.save_model(str(tmp_path / "model.json"))

        m = CryptoPredictionModel(model_dir=str(tmp_path))
        m.load()
        assert m._chronos_expert is not None
        assert m._chronos_expert.is_fitted

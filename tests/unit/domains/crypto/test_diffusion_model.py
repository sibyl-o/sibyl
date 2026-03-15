"""Tests for TimeGrad diffusion forecasting crypto expert."""

import json

import numpy as np
import pandas as pd
import pytest

try:
    import torch

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

skipif_no_torch = pytest.mark.skipif(not HAS_TORCH, reason="torch required")


@skipif_no_torch
class TestDiffusionConfigDefaults:
    """Test default configuration values."""

    def test_config_defaults(self):
        from sibyl.domains.crypto.diffusion_model import DiffusionConfig

        cfg = DiffusionConfig()
        assert cfg.lookback == 30
        assert cfg.hidden_dim == 64
        assert cfg.n_gru_layers == 2
        assert cfg.n_diffusion_steps == 100
        assert cfg.n_inference_steps == 50
        assert cfg.n_samples == 100
        assert cfg.beta_start == 0.0001
        assert cfg.beta_end == 0.02
        assert cfg.dropout == 0.1
        assert cfg.n_epochs == 50
        assert cfg.batch_size == 32
        assert cfg.lr == 1e-3


@skipif_no_torch
class TestNoiseSchedule:
    """Test the linear beta noise schedule."""

    def test_noise_schedule_shapes(self):
        """alpha_bar shape matches n_diffusion_steps."""
        from sibyl.domains.crypto.diffusion_model import _NoiseSchedule

        T = 100
        schedule = _NoiseSchedule(n_steps=T, beta_start=0.0001, beta_end=0.02)
        assert schedule.betas.shape == (T,)
        assert schedule.alphas.shape == (T,)
        assert schedule.alpha_bar.shape == (T,)
        assert schedule.sqrt_alpha_bar.shape == (T,)
        assert schedule.sqrt_one_minus_alpha_bar.shape == (T,)

    def test_noise_schedule_decreasing(self):
        """alpha_bar must be monotonically decreasing (more noise over time)."""
        from sibyl.domains.crypto.diffusion_model import _NoiseSchedule

        schedule = _NoiseSchedule(n_steps=50, beta_start=0.0001, beta_end=0.02)
        alpha_bar = schedule.alpha_bar.numpy()
        diffs = np.diff(alpha_bar)
        assert (diffs < 0).all(), "alpha_bar must be strictly decreasing"

    def test_noise_schedule_bounds(self):
        """alpha_bar values should be in (0, 1)."""
        from sibyl.domains.crypto.diffusion_model import _NoiseSchedule

        schedule = _NoiseSchedule(n_steps=100, beta_start=0.0001, beta_end=0.02)
        assert (schedule.alpha_bar > 0).all()
        assert (schedule.alpha_bar <= 1).all()


@skipif_no_torch
class TestGRUEncoder:
    """Test GRU encoder output shapes."""

    def test_gru_encoder_output_shape(self):
        """(B, L, F) -> (B, H) context vector."""
        from sibyl.domains.crypto.diffusion_model import _GRUEncoder

        B, L, F, H = 4, 10, 8, 16
        encoder = _GRUEncoder(input_dim=F, hidden_dim=H, n_layers=2, dropout=0.1)
        x = torch.randn(B, L, F)
        out = encoder(x)
        assert out.shape == (B, H)

    def test_gru_encoder_single_sample(self):
        """Works with batch size 1."""
        from sibyl.domains.crypto.diffusion_model import _GRUEncoder

        encoder = _GRUEncoder(input_dim=5, hidden_dim=8, n_layers=1)
        x = torch.randn(1, 10, 5)
        out = encoder(x)
        assert out.shape == (1, 8)


@skipif_no_torch
class TestDenoisingNetwork:
    """Test noise prediction network."""

    def test_denoising_network_output_shape(self):
        """(B, 1) noise prediction from (x_t, t, h)."""
        from sibyl.domains.crypto.diffusion_model import _DenoisingNetwork

        B, H = 4, 16
        denoiser = _DenoisingNetwork(hidden_dim=H)
        x_t = torch.randn(B, 1)
        t = torch.randint(0, 100, (B,))
        h = torch.randn(B, H)
        eps_pred = denoiser(x_t, t, h)
        assert eps_pred.shape == (B, 1)


@skipif_no_torch
class TestDiffusionNetwork:
    """Test the combined GRU + noise schedule + denoiser network."""

    def test_diffusion_network_forward_loss(self):
        """Training forward returns scalar MSE loss."""
        from sibyl.domains.crypto.diffusion_model import DiffusionConfig, _DiffusionNetwork

        cfg = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
        )
        net = _DiffusionNetwork(input_dim=5, config=cfg)
        x_seq = torch.randn(4, 10, 5)
        x_target = torch.randn(4)
        loss = net(x_seq, x_target)
        assert loss.shape == ()
        assert loss.item() >= 0

    def test_diffusion_network_sample(self):
        """Sample returns (B, K) trajectories."""
        from sibyl.domains.crypto.diffusion_model import DiffusionConfig, _DiffusionNetwork

        cfg = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
        )
        net = _DiffusionNetwork(input_dim=5, config=cfg)
        net.eval()
        x_seq = torch.randn(3, 10, 5)
        samples = net.sample(x_seq, n_samples=7)
        assert samples.shape == (3, 7)

    def test_diffusion_network_sample_single(self):
        """Sample works with batch size 1."""
        from sibyl.domains.crypto.diffusion_model import DiffusionConfig, _DiffusionNetwork

        cfg = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
        )
        net = _DiffusionNetwork(input_dim=5, config=cfg)
        net.eval()
        x_seq = torch.randn(1, 10, 5)
        samples = net.sample(x_seq, n_samples=3)
        assert samples.shape == (1, 3)


@skipif_no_torch
class TestDiffusionForecaster:
    """Test the public forecaster wrapper."""

    @pytest.fixture
    def tiny_config(self):
        from sibyl.domains.crypto.diffusion_model import DiffusionConfig

        return DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            n_epochs=2,
            batch_size=4,
            lr=1e-3,
        )

    def test_forecaster_fit_and_predict(self, tiny_config):
        """Full training loop with tiny config produces valid predictions."""
        from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

        model = DiffusionForecaster(input_dim=5, config=tiny_config)
        assert not model.is_fitted

        N, L, F = 20, 10, 5
        X = np.random.randn(N, L, F).astype(np.float32)
        y = np.random.rand(N).astype(np.float32)

        losses = model.fit(X, y)
        assert model.is_fitted
        assert len(losses) == 2
        assert all(isinstance(lo, float) for lo in losses)

        # Single prediction
        prob = model.predict_proba(X[0])
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

        # Batch prediction
        probs = model.predict_proba(X[:4])
        assert isinstance(probs, np.ndarray)
        assert probs.shape == (4,)
        assert (probs >= 0).all() and (probs <= 1).all()

    def test_forecaster_predict_before_fit_raises(self, tiny_config):
        """Predict before training raises RuntimeError."""
        from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

        model = DiffusionForecaster(input_dim=5, config=tiny_config)
        X = np.random.randn(10, 5).astype(np.float32)
        with pytest.raises(RuntimeError, match="not been trained"):
            model.predict_proba(X)

    def test_forecaster_save_load_roundtrip(self, tiny_config, tmp_path):
        """Save and load produces consistent model."""
        from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

        model = DiffusionForecaster(input_dim=5, config=tiny_config)
        N, L, F = 20, 10, 5
        X = np.random.randn(N, L, F).astype(np.float32)
        y = np.random.rand(N).astype(np.float32)
        model.fit(X, y)

        save_path = str(tmp_path / "diffusion")
        model.save(save_path)

        # Verify files exist
        assert (tmp_path / "diffusion" / "diffusion.pt").exists()
        assert (tmp_path / "diffusion" / "config.json").exists()

        # Verify config contents
        config_data = json.loads((tmp_path / "diffusion" / "config.json").read_text())
        assert config_data["input_dim"] == 5
        assert config_data["hidden_dim"] == 16
        assert config_data["n_diffusion_steps"] == 10
        assert config_data["fitted"] is True

        # Load and compare predictions
        loaded = DiffusionForecaster.load(save_path)
        assert loaded.is_fitted
        assert loaded.input_dim == 5
        assert loaded.config.hidden_dim == 16

        # Deterministic check: set same seed for sampling
        torch.manual_seed(42)
        orig_probs = model.predict_proba(X[:2])
        torch.manual_seed(42)
        loaded_probs = loaded.predict_proba(X[:2])
        np.testing.assert_allclose(orig_probs, loaded_probs, atol=1e-5)

    def test_forecaster_predict_single(self, tiny_config):
        """predict_single returns a float."""
        from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

        model = DiffusionForecaster(input_dim=5, config=tiny_config)
        N, L, F = 20, 10, 5
        X = np.random.randn(N, L, F).astype(np.float32)
        y = np.random.rand(N).astype(np.float32)
        model.fit(X, y)

        prob = model.predict_single(X[0])
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

    def test_forecaster_lookback_property(self, tiny_config):
        """lookback property matches config."""
        from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

        model = DiffusionForecaster(input_dim=5, config=tiny_config)
        assert model.lookback == 10

    def test_forecaster_nan_input_handled(self, tiny_config):
        """NaN inputs are handled gracefully."""
        from sibyl.domains.crypto.diffusion_model import DiffusionForecaster

        model = DiffusionForecaster(input_dim=5, config=tiny_config)
        model._fitted = True

        X = np.random.randn(10, 5).astype(np.float32)
        X[0, 0] = np.nan
        prob = model.predict_proba(X)
        assert isinstance(prob, float)
        assert not np.isnan(prob)


@skipif_no_torch
class TestDiffusionTrainer:
    """Test the trainer class."""

    def test_trainer_builds_sequences(self):
        """_build_sequences produces correct shapes."""
        from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer

        trainer = DiffusionTrainer()
        n_rows = 50
        n_features = 5
        lookback = 10

        df = pd.DataFrame(
            np.random.randn(n_rows, n_features),
            columns=[f"f{i}" for i in range(n_features)],
        )
        df["label"] = np.random.rand(n_rows)

        X_seq, y_seq = trainer._build_sequences(
            df,
            [f"f{i}" for i in range(n_features)],
            "label",
            lookback,
        )

        expected_n = n_rows - lookback
        assert X_seq.shape == (expected_n, lookback, n_features)
        assert y_seq.shape == (expected_n,)

    def test_trainer_builds_sequences_too_short(self):
        """Returns empty arrays when DataFrame is shorter than lookback."""
        from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer

        trainer = DiffusionTrainer()
        df = pd.DataFrame(
            np.random.randn(5, 3),
            columns=["f0", "f1", "f2"],
        )
        df["label"] = np.random.rand(5)

        X_seq, y_seq = trainer._build_sequences(
            df,
            ["f0", "f1", "f2"],
            "label",
            lookback=10,
        )
        assert X_seq.shape[0] == 0
        assert y_seq.shape[0] == 0

    def test_trainer_full_train(self):
        """Full training loop through DiffusionTrainer produces fitted model."""
        from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer

        trainer = DiffusionTrainer()
        n_rows = 60
        n_features = 5
        feature_cols = [f"f{i}" for i in range(n_features)]

        df = pd.DataFrame(
            np.random.randn(n_rows, n_features),
            columns=feature_cols,
        )
        df["label"] = np.random.rand(n_rows)
        df["as_of"] = pd.date_range("2024-01-01", periods=n_rows, freq="h")

        model = trainer.train(
            df=df,
            feature_cols=feature_cols,
            label_col="label",
            lookback=10,
            n_epochs=3,
            patience=10,
            batch_size=8,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_samples=3,
            verbose=False,
        )

        assert model.is_fitted
        X_test = np.random.randn(10, n_features).astype(np.float32)
        prob = model.predict_single(X_test)
        assert isinstance(prob, float)
        assert 0 <= prob <= 1

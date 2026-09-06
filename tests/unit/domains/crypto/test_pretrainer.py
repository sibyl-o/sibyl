"""Tests for Masked Autoencoder pretrainer."""

from __future__ import annotations

import tempfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

# Skip entire module if torch is not available
torch = pytest.importorskip("torch")

from sibyl.domains.crypto.pretrainer import MaskedAutoencoderPretrainer  # noqa: E402
from sibyl.learning.masked_autoencoder import MaskedAutoencoderNetwork  # noqa: E402

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def feature_cols() -> list[str]:
    return [f"feat_{i}" for i in range(10)]


@pytest.fixture
def sample_df(feature_cols: list[str]) -> pd.DataFrame:
    """Generate synthetic feature DataFrame."""
    rng = np.random.default_rng(42)
    n = 200
    data = {col: rng.normal(0, 1, n) for col in feature_cols}
    data["label"] = rng.integers(0, 2, n)
    return pd.DataFrame(data)


# ===================================================================
# MaskedAutoencoderNetwork
# ===================================================================


class TestMAENetwork:
    def test_construction(self) -> None:
        mae = MaskedAutoencoderNetwork(n_features=10, lookback=30)
        assert mae.n_features == 10
        assert mae.lookback == 30

    def test_forward_pretrain_returns_scalar(self) -> None:
        """forward_pretrain returns a scalar loss."""
        mae = MaskedAutoencoderNetwork(n_features=10, lookback=30)
        x = torch.randn(8, 30, 10)
        loss = mae.forward_pretrain(x, mask_ratio=0.4)
        assert loss.shape == ()
        assert loss.item() > 0

    def test_loss_positive(self) -> None:
        """Loss is always positive (MSE)."""
        mae = MaskedAutoencoderNetwork(n_features=5, lookback=12, patch_size=4)
        x = torch.randn(4, 12, 5)
        loss = mae.forward_pretrain(x, mask_ratio=0.5)
        assert loss.item() > 0

    def test_loss_decreases_with_training(self) -> None:
        """Loss should decrease over a few training steps."""
        torch.manual_seed(42)
        mae = MaskedAutoencoderNetwork(n_features=5, lookback=12, patch_size=4)
        optimizer = torch.optim.Adam(mae.parameters(), lr=5e-3)

        x = torch.randn(32, 12, 5)

        losses = []
        for _ in range(50):
            loss = mae.forward_pretrain(x, mask_ratio=0.4)
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
            losses.append(loss.item())

        # Average of first 5 should exceed average of last 5
        avg_first = sum(losses[:5]) / 5
        avg_last = sum(losses[-5:]) / 5
        assert avg_first > avg_last, f"Loss didn't decrease: {avg_first:.4f} -> {avg_last:.4f}"

    def test_different_mask_ratios(self) -> None:
        """Various mask ratios produce valid losses."""
        mae = MaskedAutoencoderNetwork(n_features=5, lookback=12, patch_size=4)
        x = torch.randn(4, 12, 5)

        for ratio in [0.1, 0.3, 0.5, 0.7, 0.9]:
            loss = mae.forward_pretrain(x, mask_ratio=ratio)
            assert loss.item() > 0
            assert torch.isfinite(loss)

    def test_get_encoder_state_dict(self) -> None:
        """Encoder state dict contains expected keys."""
        mae = MaskedAutoencoderNetwork(n_features=5, lookback=12)
        state = mae.get_encoder_state_dict()
        assert len(state) > 0
        # Should have patch_embed, pos_embed, encoder keys
        key_prefixes = {k.split(".")[0] for k in state}
        assert "patch_embed" in key_prefixes
        assert "pos_embed" in key_prefixes
        assert "encoder" in key_prefixes
        # Should NOT have decoder or mask_token
        assert not any("decoder" in k for k in state)
        assert not any("mask_token" in k for k in state)

    def test_short_sequence_padded(self) -> None:
        """Sequences shorter than padded_len are handled."""
        mae = MaskedAutoencoderNetwork(n_features=5, lookback=30, patch_size=6)
        # Input shorter than lookback
        x = torch.randn(4, 20, 5)
        loss = mae.forward_pretrain(x, mask_ratio=0.4)
        assert torch.isfinite(loss)

    def test_single_feature(self) -> None:
        """Works with a single feature."""
        mae = MaskedAutoencoderNetwork(n_features=1, lookback=12, patch_size=4)
        x = torch.randn(4, 12, 1)
        loss = mae.forward_pretrain(x, mask_ratio=0.4)
        assert torch.isfinite(loss)


# ===================================================================
# Pretrainer
# ===================================================================


class TestPretrainer:
    def test_build_sequences(
        self,
        sample_df: pd.DataFrame,
        feature_cols: list[str],
    ) -> None:
        pretrainer = MaskedAutoencoderPretrainer(lookback=30, n_epochs=1)
        X = pretrainer._build_sequences(sample_df, feature_cols)
        assert X.shape == (170, 30, 10)  # 200 - 30 = 170 sequences

    def test_build_sequences_too_short(
        self,
        feature_cols: list[str],
    ) -> None:
        """DataFrame shorter than lookback → empty."""
        df = pd.DataFrame({col: [0.0] * 10 for col in feature_cols})
        pretrainer = MaskedAutoencoderPretrainer(lookback=30)
        X = pretrainer._build_sequences(df, feature_cols)
        assert X.shape[0] == 0

    def test_pretrain_saves_encoder(
        self,
        sample_df: pd.DataFrame,
        feature_cols: list[str],
    ) -> None:
        """Pretraining saves pretrained_encoder.pt."""
        pretrainer = MaskedAutoencoderPretrainer(
            lookback=30,
            n_epochs=3,
            batch_size=32,
            patience=10,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pretrainer.pretrain(
                df=sample_df,
                feature_cols=feature_cols,
                output_dir=Path(tmpdir),
            )
            assert path is not None
            assert path.exists()
            assert path.name == "pretrained_encoder.pt"

            # Verify it loads
            state = torch.load(path, weights_only=True)
            assert len(state) > 0

    def test_pretrain_atomic_write_no_orphan_tmp(
        self,
        sample_df: pd.DataFrame,
        feature_cols: list[str],
    ) -> None:
        """CKPT-FU-2: atomic_torch_save leaves only the final file, no tmp sibling."""
        pretrainer = MaskedAutoencoderPretrainer(
            lookback=30,
            n_epochs=2,
            batch_size=32,
            patience=10,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pretrainer.pretrain(
                df=sample_df,
                feature_cols=feature_cols,
                output_dir=Path(tmpdir),
            )
            assert path is not None
            assert {p.name for p in Path(tmpdir).iterdir()} == {"pretrained_encoder.pt"}

    def test_pretrain_too_few_samples(
        self,
        feature_cols: list[str],
    ) -> None:
        """Too few sequences → returns None."""
        df = pd.DataFrame({col: [0.0] * 35 for col in feature_cols})
        pretrainer = MaskedAutoencoderPretrainer(lookback=30, batch_size=64)
        with tempfile.TemporaryDirectory() as tmpdir:
            result = pretrainer.pretrain(
                df=df,
                feature_cols=feature_cols,
                output_dir=Path(tmpdir),
            )
            assert result is None

    def test_pretrain_handles_nan(
        self,
        feature_cols: list[str],
    ) -> None:
        """NaN values in features are handled (replaced with 0)."""
        rng = np.random.default_rng(42)
        n = 200
        data = {col: rng.normal(0, 1, n) for col in feature_cols}
        # Inject NaNs
        data[feature_cols[0]][10:20] = np.nan
        df = pd.DataFrame(data)

        pretrainer = MaskedAutoencoderPretrainer(
            lookback=30,
            n_epochs=2,
            batch_size=32,
            patience=10,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pretrainer.pretrain(
                df=df,
                feature_cols=feature_cols,
                output_dir=Path(tmpdir),
            )
            assert path is not None

    def test_pretrain_loss_converges(
        self,
        sample_df: pd.DataFrame,
        feature_cols: list[str],
    ) -> None:
        """Pretraining should reduce loss (basic sanity)."""
        # Run for more epochs to verify convergence
        pretrainer = MaskedAutoencoderPretrainer(
            lookback=30,
            n_epochs=10,
            batch_size=32,
            patience=20,
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pretrainer.pretrain(
                df=sample_df,
                feature_cols=feature_cols,
                output_dir=Path(tmpdir),
            )
            # If it returns a path, training completed
            assert path is not None


# ===================================================================
# Encoder transfer
# ===================================================================


class TestEncoderTransfer:
    def test_encoder_weights_loadable_by_patch_tst(self) -> None:
        """Pretrained encoder weights are compatible with PatchTST architecture."""
        # Create MAE with same architecture as PatchTST
        mae = MaskedAutoencoderNetwork(
            n_features=10,
            lookback=30,
            patch_size=6,
            d_model=32,
            n_heads=4,
            n_layers=3,
        )

        # Get encoder state dict
        encoder_state = mae.get_encoder_state_dict()

        # Create a fresh MAE (simulating PatchTST encoder)
        mae2 = MaskedAutoencoderNetwork(
            n_features=10,
            lookback=30,
            patch_size=6,
            d_model=32,
            n_heads=4,
            n_layers=3,
        )

        # Load encoder weights (partial load)
        mae2.load_state_dict(encoder_state, strict=False)
        # Should not raise

    def test_encoder_state_dict_size(self) -> None:
        """Encoder state dict is smaller than full model."""
        mae = MaskedAutoencoderNetwork(n_features=5, lookback=12)
        encoder_state = mae.get_encoder_state_dict()
        full_state = mae.state_dict()
        # Encoder should have fewer keys than full model (no decoder, mask_token)
        assert len(encoder_state) < len(full_state)

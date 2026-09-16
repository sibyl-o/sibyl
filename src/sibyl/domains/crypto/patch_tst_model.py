"""PatchTST (channel-independent patched time series transformer) for crypto prediction.

Architecture: channel-independent patch embedding → TransformerEncoder → output head.
Based on Nie et al. 2023 "A Time Series is Worth 64 Words".

Each feature channel is independently split into non-overlapping patches,
projected to d_model, then processed by a shared Transformer encoder.
Channel representations are aggregated via mean-pooling and fed through a
linear output head to produce a binary probability.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, TabPFN, and TFT.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file
from sibyl.learning.sequence_expert import SequenceExpert

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as torch_F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    torch_F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError("PatchTSTModel requires PyTorch. Install with: pip install 'sibyl[deep]'")


class _PatchTSTNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Channel-independent patch embedding → Transformer encoder → binary head."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 30,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_dim = input_dim
        self.patch_size = patch_size
        self.d_model = d_model

        # Compute number of patches (ceil to handle non-divisible lookback)
        self.n_patches = math.ceil(lookback / patch_size)
        self.padded_len = self.n_patches * patch_size

        # Per-channel patch embedding (channel-independent)
        self.patch_embed = nn.Linear(patch_size, d_model)

        # Learnable positional encoding for patches
        self.pos_embed = nn.Parameter(torch.zeros(1, self.n_patches, d_model))
        nn.init.trunc_normal_(self.pos_embed, std=0.02)

        # Transformer encoder (shared across all channels)
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=d_ff,
            dropout=dropout,
            batch_first=True,
            activation="gelu",
        )
        self.encoder = nn.TransformerEncoder(
            encoder_layer,
            num_layers=n_layers,
        )

        # Channel aggregation -> binary output
        # After encoder: (B*F, n_patches, d_model) -> mean pool -> (B*F, d_model)
        # Reshape to (B, F*d_model) -> output head
        self.head = nn.Sequential(
            nn.Linear(input_dim * d_model, d_model),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(d_model, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass: (B, L, F) -> (B, 1) probabilities."""
        B, L, n_feat = x.shape

        # Pad if needed: (B, L, F) -> (B, padded_len, F)
        if L < self.padded_len:
            x = torch_F.pad(x, (0, 0, 0, self.padded_len - L))

        # Transpose to channel-first: (B, F, padded_len)
        x = x.transpose(1, 2)

        # Reshape to patches: (B*F, n_patches, patch_size)
        x = x.reshape(B * n_feat, self.n_patches, self.patch_size)

        # Embed patches: (B*F, n_patches, d_model)
        x = self.patch_embed(x) + self.pos_embed

        # Transformer encoder: (B*F, n_patches, d_model)
        x = self.encoder(x)

        # Mean pool over patches: (B*F, d_model)
        x = x.mean(dim=1)

        # Reshape back: (B, F*d_model)
        x = x.reshape(B, -1)

        # Output head: (B, 1)
        out: torch.Tensor = self.head(x)
        return out


class PatchTSTModel(SequenceExpert):
    """PatchTST for crypto probability prediction.

    Input: (batch, lookback, features) sequence of feature vectors
    Output: P(event) as a single probability

    Designed to integrate as a DirichletStacker expert via predict_proba().
    """

    def __init__(
        self,
        input_dim: int = 97,
        lookback: int = 30,
        patch_size: int = 6,
        d_model: int = 32,
        n_heads: int = 4,
        n_layers: int = 3,
        d_ff: int = 64,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self._lookback = lookback
        self.patch_size = patch_size
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.d_ff = d_ff
        self.dropout = dropout

        self._net = _PatchTSTNetwork(
            input_dim=input_dim,
            lookback=lookback,
            patch_size=patch_size,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            d_ff=d_ff,
            dropout=dropout,
        )
        self._fitted = False

    @property
    def lookback(self) -> int:
        return self._lookback

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict_proba(self, X_seq: np.ndarray) -> np.ndarray | float:
        """Predict probabilities from feature sequences.

        Args:
            X_seq: Array of shape (batch, lookback, features) or
                   (lookback, features) for a single sample.

        Returns:
            Array of probabilities, shape (batch,) or scalar for single sample.
        """
        _check_torch()

        if not self._fitted:
            raise RuntimeError("PatchTSTModel has not been trained. Call train() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]  # (1, L, F)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_seq.astype(np.float32))
            x = torch.nan_to_num(x, nan=0.0)
            probs = self._net(x).squeeze(-1).cpu().numpy()

        return float(probs[0]) if single else probs

    def predict_single(self, feature_sequence: np.ndarray) -> float:
        """Predict a single probability from a (lookback, features) array.

        Convenience wrapper for DirichletStacker integration.
        """
        prob = self.predict_proba(feature_sequence)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    def save(self, path: str) -> None:
        """Save model to directory."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "input_dim": self.input_dim,
            "lookback": self._lookback,
            "patch_size": self.patch_size,
            "d_model": self.d_model,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "d_ff": self.d_ff,
            "dropout": self.dropout,
            "fitted": self._fitted,
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "patch_tst_model.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> PatchTSTModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "patch_tst_model.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"patch_tst checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and patch_tst_model.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        model = cls(
            input_dim=meta["input_dim"],
            lookback=meta["lookback"],
            patch_size=meta.get("patch_size", 6),
            d_model=meta.get("d_model", 32),
            n_heads=meta.get("n_heads", 4),
            n_layers=meta.get("n_layers", 3),
            d_ff=meta.get("d_ff", 64),
            dropout=meta.get("dropout", 0.1),
        )
        model._net.load_state_dict(
            torch.load(weights_path, weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        return model

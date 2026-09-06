"""TS2Vec temporal contrastive learning for time series representation.

Self-supervised pre-training on unlabeled OHLCV sequences. Produces frozen
d-dimensional embeddings that can be appended to the feature matrix, improving
all downstream models.

Based on: Yue et al. 2022 "TS2Vec: Towards Universal Representation of
Time Series" (https://arxiv.org/abs/2106.10466).

Architecture:
    Input (B, L, F) -> dilated CNN encoder -> representations (B, L, D)

    Hierarchical contrastive loss:
      - Timestamp level: same position in augmented views are positive pairs
      - Instance level: same series across augmentations are positive
      - Random cropping + timestamp masking augmentation

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError("TS2VecEncoder requires PyTorch. Install with: pip install 'sibyl[deep]'")


def _get_device() -> Any:
    """Get device, preferring centralized DeviceManager."""
    try:
        from sibyl.learning.device import get_device

        return get_device()
    except ImportError:
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


@dataclass
class TS2VecConfig:
    """Configuration for TS2Vec encoder."""

    embed_dim: int = 64
    hidden_dim: int = 64
    n_layers: int = 10  # dilated CNN layers
    n_epochs: int = 200
    batch_size: int = 32
    lr: float = 1e-3
    temporal_unit: int = 0  # hierarchical loss granularity
    mask_ratio: float = 0.5  # timestamp masking ratio
    dropout: float = 0.1


class _DilatedConvBlock(_BaseModule):  # type: ignore[valid-type, misc]
    """Single dilated causal conv block with residual connection."""

    def __init__(
        self,
        channels: int,
        kernel_size: int = 3,
        dilation: int = 1,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        padding = (kernel_size - 1) * dilation  # causal padding
        self.conv = nn.Conv1d(
            channels,
            channels,
            kernel_size,
            dilation=dilation,
            padding=padding,
        )
        self.norm = nn.LayerNorm(channels)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x: Any) -> Any:
        """x: (B, C, L) -> (B, C, L)."""
        # Causal: trim right side
        residual = x
        out = self.conv(x)
        out = out[..., : x.size(-1)]  # trim to causal
        # LayerNorm expects (B, L, C) so transpose
        out = out.transpose(1, 2)
        out = self.norm(out)
        out = out.transpose(1, 2)
        out = F.gelu(out)
        out = self.dropout(out)
        return out + residual


class _TS2VecNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Dilated CNN encoder for TS2Vec."""

    def __init__(self, input_dim: int, config: TS2VecConfig) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, config.hidden_dim)

        # Build dilated conv stack
        layers = []
        for i in range(config.n_layers):
            dilation = 2**i
            layers.append(
                _DilatedConvBlock(
                    config.hidden_dim,
                    kernel_size=3,
                    dilation=dilation,
                    dropout=config.dropout,
                )
            )
        self.conv_layers = nn.ModuleList(layers)
        self.output_proj = nn.Linear(config.hidden_dim, config.embed_dim)

    def forward(self, x: Any) -> Any:
        """x: (B, L, F) -> (B, L, D) representations."""
        # Project input features to hidden dim
        h = self.input_proj(x)  # (B, L, H)

        # Conv layers expect (B, C, L)
        h = h.transpose(1, 2)
        for conv in self.conv_layers:
            h = conv(h)

        # Back to (B, L, H) then project to embed_dim
        h = h.transpose(1, 2)
        return self.output_proj(h)  # (B, L, D)


def _hierarchical_contrastive_loss(
    z1: Any,
    z2: Any,
    temporal_unit: int = 0,
) -> Any:
    """Hierarchical contrastive loss across temporal scales.

    At each scale, matching timestamps across the two augmented views
    are positive pairs; all other timestamps are negatives.

    Args:
        z1, z2: (B, L, D) representations of two augmented views
        temporal_unit: minimum temporal granularity

    Returns:
        Scalar loss (mean across all temporal scales).
    """
    loss = torch.tensor(0.0, device=z1.device)
    n_scales = 0

    B, L, D = z1.shape

    while L > 1:
        if n_scales >= temporal_unit or temporal_unit == 0:
            # Instance-wise contrastive loss at this scale
            # Positive pairs: (z1[b, t], z2[b, t]) for same b, t
            # Negatives: all other timestamps in the batch

            # Flatten batch and time: (B*L, D)
            flat1 = z1.reshape(-1, D)
            flat2 = z2.reshape(-1, D)

            # Cosine similarity matrix
            sim = F.cosine_similarity(flat1.unsqueeze(1), flat2.unsqueeze(0), dim=-1)
            # sim[i, j] = cos(z1_flat[i], z2_flat[j])

            # Positive pairs are on the diagonal
            # Use InfoNCE loss with temperature
            temperature = 0.5
            sim = sim / temperature

            # Labels: diagonal elements are positives
            labels = torch.arange(sim.size(0), device=sim.device)
            loss_scale = F.cross_entropy(sim, labels)
            loss = loss + loss_scale

        n_scales += 1

        # Pool by 2 along temporal dimension (max pool)
        if L % 2 != 0:
            z1 = z1[:, :-1, :]
            z2 = z2[:, :-1, :]
            L = L - 1

        z1 = z1.reshape(B, L // 2, 2, D).max(dim=2).values
        z2 = z2.reshape(B, L // 2, 2, D).max(dim=2).values
        L = L // 2

    return loss / max(n_scales, 1)


def _random_crop(x: Any, min_len: int = 2) -> tuple[Any, Any]:
    """Generate two identical random crops of x for contrastive learning.

    Both crops share the same start position and length so that position
    ``t`` in crop1 and position ``t`` in crop2 correspond to the same
    original timestamp.  Augmentation diversity comes from the downstream
    timestamp masking, not from different crop positions -- this is
    critical for TS2Vec where positive pairs must be the *same* timestamp
    across two augmented views (Yue et al. 2022, Section 3.2).

    Args:
        x: (B, L, F) input
        min_len: minimum crop length

    Returns:
        Two crops with the same start and length (cloned independently).
    """
    B, L, F = x.shape
    crop_len = max(min_len, int(torch.randint(min_len, L + 1, (1,)).item()))

    max_start = L - crop_len
    if max_start <= 0:
        # Sequence too short for cropping -- return full with clone
        return x.clone(), x.clone()

    # Same start position for both crops so timestamps align
    start = int(torch.randint(0, max_start + 1, (1,)).item())

    return (
        x[:, start : start + crop_len].clone(),
        x[:, start : start + crop_len].clone(),
    )


def _timestamp_mask(x: Any, mask_ratio: float = 0.5) -> Any:
    """Apply random timestamp masking (zero out random timesteps).

    Args:
        x: (B, L, F) input
        mask_ratio: fraction of timestamps to mask

    Returns:
        Masked version of x.
    """
    B, L, F = x.shape
    mask = torch.rand(B, L, 1, device=x.device) > mask_ratio
    return x * mask.float()


class TS2VecEncoder:
    """Self-supervised time series encoder using contrastive learning.

    Trains on unlabeled sequences via hierarchical contrastive loss.
    After training, produces fixed-dimensional embeddings that can be
    appended to feature matrices for downstream tasks.

    Example::

        encoder = TS2VecEncoder(input_dim=31)
        encoder.pretrain(X_unlabeled)  # (N, L, 31)
        embeddings = encoder.encode(X_new)  # (N, 64)
    """

    def __init__(self, input_dim: int, config: TS2VecConfig | None = None) -> None:
        _check_torch()
        self._config = config or TS2VecConfig()
        self._input_dim = input_dim
        self._network: Any = None
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @property
    def embed_dim(self) -> int:
        return self._config.embed_dim

    def pretrain(self, X: np.ndarray, verbose: bool = True) -> list[float]:
        """Pre-train encoder on unlabeled sequences.

        Args:
            X: (N, L, F) unlabeled sequences
            verbose: log training progress

        Returns:
            List of per-epoch losses.
        """
        _check_torch()
        device = _get_device()

        self._network = _TS2VecNetwork(self._input_dim, self._config)
        self._network = self._network.to(device)

        optimizer = torch.optim.AdamW(
            self._network.parameters(),
            lr=self._config.lr,
        )

        # Convert to tensor
        X_tensor = torch.tensor(X, dtype=torch.float32)
        N = X_tensor.size(0)

        losses: list[float] = []
        self._network.train()

        for epoch in range(self._config.n_epochs):
            epoch_loss = 0.0
            n_batches = 0

            # Shuffle
            perm = torch.randperm(N)

            for i in range(0, N, self._config.batch_size):
                batch_idx = perm[i : i + self._config.batch_size]
                batch = X_tensor[batch_idx].to(device)

                # Generate two augmented views
                crop1, crop2 = _random_crop(batch)
                view1 = _timestamp_mask(crop1, self._config.mask_ratio)
                view2 = _timestamp_mask(crop2, self._config.mask_ratio)

                # Forward pass
                z1 = self._network(view1)
                z2 = self._network(view2)

                # Hierarchical contrastive loss
                loss = _hierarchical_contrastive_loss(
                    z1,
                    z2,
                    self._config.temporal_unit,
                )

                optimizer.zero_grad()
                loss.backward()
                optimizer.step()

                epoch_loss += loss.item()
                n_batches += 1

            avg_loss = epoch_loss / max(n_batches, 1)
            losses.append(avg_loss)

            if verbose and (epoch + 1) % 20 == 0:
                logger.info(
                    "TS2Vec epoch %d/%d loss=%.4f",
                    epoch + 1,
                    self._config.n_epochs,
                    avg_loss,
                )

        self._fitted = True
        logger.info("TS2Vec pre-training complete, %d epochs", self._config.n_epochs)
        return losses

    def encode(self, X: np.ndarray) -> np.ndarray:
        """Encode sequences to fixed-dimensional embeddings.

        Args:
            X: (N, L, F) sequences

        Returns:
            (N, embed_dim) embeddings (mean-pooled over time).
        """
        if not self._fitted or self._network is None:
            raise RuntimeError("TS2VecEncoder not fitted. Call pretrain() first.")

        _check_torch()
        device = _get_device()

        self._network.eval()
        X_tensor = torch.tensor(X, dtype=torch.float32).to(device)

        with torch.no_grad():
            z = self._network(X_tensor)  # (N, L, D)
            # Mean pool over time dimension
            embeddings = z.mean(dim=1)  # (N, D)

        return embeddings.cpu().numpy()  # type: ignore[no-any-return]

    def save(self, path: str) -> None:
        """Save encoder to directory."""
        if self._network is None:
            raise RuntimeError("No network to save")

        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        config_data = {
            "input_dim": self._input_dim,
            "config": asdict(self._config),
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._network.state_dict(),
            save_dir / "encoder.pt",
            config_data,
            save_dir / "config.json",
        )
        logger.info("TS2Vec encoder saved to %s", save_dir)

    @classmethod
    def load(cls, path: str) -> TS2VecEncoder:
        """Load encoder from directory."""
        _check_torch()
        load_dir = Path(path)

        config_data = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "encoder.pt"
        expected_sha256 = config_data.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"ts2vec checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and encoder.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        input_dim = config_data["input_dim"]
        config = TS2VecConfig(**config_data["config"])

        encoder = cls(input_dim, config)
        encoder._network = _TS2VecNetwork(input_dim, config)

        device = _get_device()
        state = torch.load(weights_path, map_location=device, weights_only=True)
        encoder._network.load_state_dict(state)
        encoder._network = encoder._network.to(device)
        encoder._network.eval()
        encoder._fitted = True

        logger.info("TS2Vec encoder loaded from %s", load_dir)
        return encoder

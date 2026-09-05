"""WaveNet dilated causal convolutions for crypto probability prediction.

Architecture: dilated causal conv1d stacks with gated activations and skip
connections. Multi-scale temporal pattern capture via exponentially increasing
dilation factors (1, 2, 4, 8, ...).

Based on van den Oord et al. 2016 "WaveNet: A Generative Model for Raw Audio",
adapted for binary classification of prediction market outcomes.

Input: (batch, lookback, features) → probability of contract YES outcome.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, TabPFN, TFT, PatchTST, Mamba, iTransformer, and KAN.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_torch_save, atomic_write_text
from sibyl.learning.sequence_expert import SequenceExpert, SequenceNormalizer

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

from sibyl.learning.device import get_device  # noqa: E402

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "WaveNetCryptoModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


@dataclass
class WaveNetConfig:
    """Configuration for WaveNet model."""

    lookback: int = 30
    residual_channels: int = 32
    skip_channels: int = 32
    n_blocks: int = 2
    n_layers: int = 4  # per block, dilations 1,2,4,...,2^(n_layers-1)
    kernel_size: int = 2
    dropout: float = 0.1


class _CausalConv1d(_BaseModule):  # type: ignore[valid-type, misc]
    """Conv1d with left-padding to enforce causality.

    Pads left by ``(kernel_size - 1) * dilation`` so that ``output[t]``
    depends only on ``input[<=t]``.  Output length equals input length.

    Parameters
    ----------
    in_channels : int
        Number of input channels.
    out_channels : int
        Number of output channels.
    kernel_size : int
        Convolution kernel size.
    dilation : int
        Dilation factor.
    """

    def __init__(
        self,
        in_channels: int,
        out_channels: int,
        kernel_size: int = 2,
        dilation: int = 1,
    ) -> None:
        super().__init__()
        self.padding = (kernel_size - 1) * dilation
        self.conv = nn.Conv1d(
            in_channels,
            out_channels,
            kernel_size,
            dilation=dilation,
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(B, C, T) -> (B, out_channels, T)."""
        # Left-pad only: (left, right) = (padding, 0)
        x = nn.functional.pad(x, (self.padding, 0))
        return self.conv(x)  # type: ignore[no-any-return]


class _WaveNetBlock(_BaseModule):  # type: ignore[valid-type, misc]
    """One WaveNet block: stack of dilated causal layers with gated activations.

    For each layer ``l`` in the block, dilation = ``2^l``:
      1. Dilated causal conv → split into filter (tanh) and gate (sigmoid)
      2. Gated activation: ``tanh(filter) * sigmoid(gate)``
      3. Residual connection via 1x1 conv
      4. Skip connection via 1x1 conv (accumulated externally)

    Parameters
    ----------
    residual_channels : int
        Width of the residual path.
    skip_channels : int
        Width of each skip connection output.
    n_layers : int
        Number of dilated layers per block.
    kernel_size : int
        Kernel size for dilated convolutions.
    dropout : float
        Dropout rate applied after gated activation.
    """

    def __init__(
        self,
        residual_channels: int,
        skip_channels: int,
        n_layers: int = 4,
        kernel_size: int = 2,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.n_layers = n_layers

        self.dilated_convs = nn.ModuleList()
        self.res_convs = nn.ModuleList()
        self.skip_convs = nn.ModuleList()
        self.dropouts = nn.ModuleList()

        for layer_idx in range(n_layers):
            dilation = 2**layer_idx
            # 2x channels: first half = filter, second half = gate
            self.dilated_convs.append(
                _CausalConv1d(
                    residual_channels,
                    2 * residual_channels,
                    kernel_size=kernel_size,
                    dilation=dilation,
                )
            )
            self.res_convs.append(nn.Conv1d(residual_channels, residual_channels, 1))
            self.skip_convs.append(nn.Conv1d(residual_channels, skip_channels, 1))
            self.dropouts.append(nn.Dropout(dropout))

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, list[torch.Tensor]]:
        """Forward pass through block.

        Parameters
        ----------
        x : torch.Tensor
            (B, residual_channels, T)

        Returns
        -------
        tuple[torch.Tensor, list[torch.Tensor]]
            Residual output (B, residual_channels, T) and list of skip
            tensors (B, skip_channels, T), one per layer.
        """
        skips: list[torch.Tensor] = []

        for dilated_conv, res_conv, skip_conv, drop in zip(
            self.dilated_convs,
            self.res_convs,
            self.skip_convs,
            self.dropouts,
        ):
            h = dilated_conv(x)  # (B, 2*residual_channels, T)

            # Gated activation: split into filter and gate
            filt, gate = h.chunk(2, dim=1)
            h = torch.tanh(filt) * torch.sigmoid(gate)
            h = drop(h)

            # Skip connection
            skips.append(skip_conv(h))

            # Residual connection
            x = x + res_conv(h)

        return x, skips


class _WaveNetNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Full WaveNet: input projection → blocks → skip aggregation → output head.

    Input: (B, lookback, features)
    Output: (B, 1) probability
    """

    def __init__(self, input_dim: int, config: WaveNetConfig) -> None:
        super().__init__()
        self.config = config

        # Project input features to residual channel dimension
        self.input_proj = nn.Linear(input_dim, config.residual_channels)

        # Stacked WaveNet blocks
        self.blocks = nn.ModuleList(
            [
                _WaveNetBlock(
                    residual_channels=config.residual_channels,
                    skip_channels=config.skip_channels,
                    n_layers=config.n_layers,
                    kernel_size=config.kernel_size,
                    dropout=config.dropout,
                )
                for _ in range(config.n_blocks)
            ]
        )

        # Output head: sum skips → ReLU → 1x1 → ReLU → 1x1 → Sigmoid
        self.output_net = nn.Sequential(
            nn.ReLU(),
            nn.Conv1d(config.skip_channels, config.skip_channels, 1),
            nn.ReLU(),
            nn.Conv1d(config.skip_channels, 1, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(B, L, F) -> (B, 1) probabilities."""
        # Project: (B, L, F) -> (B, L, residual_channels)
        x = self.input_proj(x)

        # Transpose to channels-first for conv1d: (B, residual_channels, L)
        x = x.transpose(1, 2)

        # Collect all skip connections
        all_skips: list[torch.Tensor] = []
        for block in self.blocks:
            x, skips = block(x)
            all_skips.extend(skips)

        # Sum all skip connections: (B, skip_channels, L)
        skip_sum = torch.stack(all_skips, dim=0).sum(dim=0)

        # Output head: (B, skip_channels, L) -> (B, 1, L)
        out = self.output_net(skip_sum)

        # Take the last time-step and apply sigmoid: (B, 1)
        out = out[:, :, -1]
        out = torch.sigmoid(out)
        return out


class WaveNetCryptoModel(SequenceExpert):
    """WaveNet for crypto probability prediction (DirichletStacker expert).

    Input: (batch, lookback, features) sequence of feature vectors
    Output: P(event) as a single probability

    Designed to integrate as a DirichletStacker expert via predict_proba().
    """

    def __init__(
        self,
        input_dim: int = 97,
        config: WaveNetConfig | None = None,
    ) -> None:
        _check_torch()
        self.config = config or WaveNetConfig()
        self.input_dim = input_dim

        self._net = _WaveNetNetwork(input_dim, self.config)
        self._device = get_device()
        self._fitted = False
        self._normalizer: SequenceNormalizer | None = None

    @property
    def lookback(self) -> int:
        return self.config.lookback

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
            raise RuntimeError("WaveNetCryptoModel has not been trained. Call train() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]  # (1, L, F)

        X_in = X_seq.astype(np.float32)
        if self._normalizer is not None:
            X_in = self._normalizer.transform(X_in)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_in)
            x = torch.nan_to_num(x, nan=0.0)
            # Move data to the same device as the network parameters
            net_device = next(self._net.parameters()).device
            x = x.to(net_device)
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

        weights_sha256 = atomic_torch_save(self._net.state_dict(), save_dir / "wavenet.pt")

        meta = {
            "input_dim": self.input_dim,
            "lookback": self.config.lookback,
            "residual_channels": self.config.residual_channels,
            "skip_channels": self.config.skip_channels,
            "n_blocks": self.config.n_blocks,
            "n_layers": self.config.n_layers,
            "kernel_size": self.config.kernel_size,
            "dropout": self.config.dropout,
            "fitted": self._fitted,
            "normalizer": self._normalizer.to_dict() if self._normalizer is not None else None,
            "weights_sha256": weights_sha256,
        }
        # config.json written LAST, after the weights are durably in place — it is the
        # commit marker: a reader that sees it also sees the weights it hashes.
        atomic_write_text(save_dir / "config.json", json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> WaveNetCryptoModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "wavenet.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"wavenet checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and wavenet.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        config = WaveNetConfig(
            lookback=meta.get("lookback", 30),
            residual_channels=meta.get("residual_channels", 32),
            skip_channels=meta.get("skip_channels", 32),
            n_blocks=meta.get("n_blocks", 2),
            n_layers=meta.get("n_layers", 4),
            kernel_size=meta.get("kernel_size", 2),
            dropout=meta.get("dropout", 0.1),
        )
        model = cls(input_dim=meta["input_dim"], config=config)
        model._net.load_state_dict(
            torch.load(load_dir / "wavenet.pt", weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        model._normalizer = SequenceNormalizer.from_dict(meta.get("normalizer"))
        return model

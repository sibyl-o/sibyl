"""Temporal Fusion Transformer for equity return prediction.

Adapts the TFT architecture (Lim et al. 2021) for equities, with interpretable
attention over static covariates (sector, market-cap size) and temporal covariates
(price, volume, fundamentals). The model produces P(outperform) as a single
probability for binary prediction tasks.

Key differences from the crypto TFT:
- Explicit static vs temporal feature separation (sector one-hot is constant,
  not repeated per time step — the model learns a static context embedding)
- Default lookback of 60 trading days (vs 30 for crypto)
- Static context conditions the GRN variable selection network

Architecture:
    static_input -> Static GRN -> context_vector
    temporal_input -> Variable Selection (conditioned on context) -> LSTM -> Attention -> output

~300K parameters (default config), trains in <10 min on CPU for typical datasets.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
    import torch.nn.functional as F  # noqa: N812
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    """Raise ImportError if torch is not available."""
    if torch is None:
        msg = "EquitiesTFTModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        raise ImportError(msg)


@dataclass(frozen=True)
class EquitiesTFTConfig:
    """Configuration for the equities Temporal Fusion Transformer.

    Attributes:
        static_dim: Dimension of static covariates (e.g. 11 GICS sectors one-hot).
        temporal_dim: Dimension of temporal covariates per time step
            (OHLCV + fundamentals).
        hidden_dim: Hidden dimension for GRN, LSTM, and attention layers.
        n_heads: Number of attention heads in the multi-head self-attention.
        n_temporal_layers: Number of stacked LSTM layers.
        dropout: Dropout rate applied throughout the network.
        learning_rate: Adam optimizer learning rate.
        n_epochs: Maximum number of training epochs.
        seq_length: Number of trading-day time steps in the lookback window.
        batch_size: Mini-batch size for training.
        patience: Early stopping patience (epochs without val-loss improvement).
    """

    static_dim: int = 11
    temporal_dim: int = 20
    hidden_dim: int = 64
    n_heads: int = 4
    n_temporal_layers: int = 2
    dropout: float = 0.1
    learning_rate: float = 1e-3
    n_epochs: int = 50
    seq_length: int = 60
    batch_size: int = 64
    patience: int = 8


# ---------------------------------------------------------------------------
# Internal building blocks
# ---------------------------------------------------------------------------


class _GatedResidualNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Gated Residual Network (Lim et al. 2021).

    Architecture: input -> Linear -> ELU -> Linear -> Dropout -> GLU gate
    + skip connection -> LayerNorm.

    An optional *context* input is concatenated before the first linear layer,
    allowing static covariates to condition temporal processing.
    """

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int,
        output_dim: int,
        dropout: float = 0.1,
        context_dim: int = 0,
    ) -> None:
        super().__init__()
        self.fc1 = nn.Linear(input_dim + context_dim, hidden_dim)
        self.fc2 = nn.Linear(hidden_dim, output_dim * 2)  # *2 for GLU split
        self.skip = nn.Linear(input_dim, output_dim) if input_dim != output_dim else None
        self.norm = nn.LayerNorm(output_dim)
        self.dropout = nn.Dropout(dropout)

    def forward(
        self,
        x: torch.Tensor,
        context: torch.Tensor | None = None,
    ) -> torch.Tensor:
        """Forward: (..., input_dim) -> (..., output_dim)."""
        if context is not None:
            inp = torch.cat([x, context], dim=-1)
        else:
            inp = x

        h = F.elu(self.fc1(inp))
        h = self.dropout(self.fc2(h))

        # GLU gate: split into value and gate halves
        h1, h2 = h.chunk(2, dim=-1)
        h = h1 * torch.sigmoid(h2)

        # Skip connection + layer norm
        skip = self.skip(x) if self.skip is not None else x
        return self.norm(h + skip)  # type: ignore[no-any-return]


class _TemporalFusionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Full TFT network with static context → temporal variable selection → LSTM → attention.

    Static features are encoded through a GRN to produce a context vector that
    conditions the temporal variable selection and LSTM initial state.  This
    makes attention weights *interpretable* — they reflect how the model weighs
    different time steps given the stock's static characteristics.
    """

    def __init__(
        self,
        static_dim: int,
        temporal_dim: int,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_temporal_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.static_dim = static_dim
        self.temporal_dim = temporal_dim
        self.hidden_dim = hidden_dim

        # Static context encoder
        self.static_grn = _GatedResidualNetwork(
            static_dim,
            hidden_dim,
            hidden_dim,
            dropout,
        )

        # Temporal input projection (conditioned on static context)
        self.temporal_grn = _GatedResidualNetwork(
            temporal_dim,
            hidden_dim,
            hidden_dim,
            dropout,
            context_dim=hidden_dim,
        )

        # LSTM encoder
        self.lstm = nn.LSTM(
            hidden_dim,
            hidden_dim,
            num_layers=n_temporal_layers,
            batch_first=True,
            dropout=dropout if n_temporal_layers > 1 else 0,
        )

        # Multi-head self-attention over LSTM outputs
        self.attention = nn.MultiheadAttention(
            hidden_dim,
            n_heads,
            dropout=dropout,
            batch_first=True,
        )
        self.attn_norm = nn.LayerNorm(hidden_dim)

        # Output head: binary probability
        self.output_head = nn.Sequential(
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim // 2, 1),
            nn.Sigmoid(),
        )

    def forward(
        self,
        static: torch.Tensor,
        temporal: torch.Tensor,
    ) -> torch.Tensor:
        """Forward pass.

        Args:
            static: (B, S) static feature vector (e.g. sector one-hot).
            temporal: (B, L, T) temporal feature sequence.

        Returns:
            (B, 1) probability tensor.
        """
        # Encode static context: (B, S) -> (B, H)
        ctx = self.static_grn(static)

        # Expand context for each time step: (B, H) -> (B, L, H)
        ctx_expanded = ctx.unsqueeze(1).expand(-1, temporal.size(1), -1)

        # Project temporal features conditioned on static context
        h = self.temporal_grn(temporal, context=ctx_expanded)  # (B, L, H)

        # LSTM encoding
        lstm_out, _ = self.lstm(h)  # (B, L, H)

        # Self-attention with residual + norm
        attn_out, _ = self.attention(lstm_out, lstm_out, lstm_out)
        attn_out = self.attn_norm(lstm_out + attn_out)  # (B, L, H)

        # Last time-step representation
        last = attn_out[:, -1, :]  # (B, H)
        return self.output_head(last)  # type: ignore[no-any-return]  # (B, 1)

    def get_attention_weights(
        self,
        static: torch.Tensor,
        temporal: torch.Tensor,
    ) -> torch.Tensor:
        """Return raw attention weights (B, n_heads, L, L)."""
        ctx = self.static_grn(static)
        ctx_expanded = ctx.unsqueeze(1).expand(-1, temporal.size(1), -1)
        h = self.temporal_grn(temporal, context=ctx_expanded)
        lstm_out, _ = self.lstm(h)
        _, attn_weights = self.attention(
            lstm_out,
            lstm_out,
            lstm_out,
            average_attn_weights=False,
        )
        result: torch.Tensor = attn_weights  # (B, n_heads, L, L)
        return result


# ---------------------------------------------------------------------------
# Public wrapper
# ---------------------------------------------------------------------------


class EquitiesTFTModel:
    """Temporal Fusion Transformer for equity return prediction.

    Input:
        - static_features: (batch, static_dim) — e.g. sector one-hot
        - temporal_features: (batch, seq_length, temporal_dim) — price/volume/fund

    Output:
        P(outperform) as a single probability via ``predict_proba()``.

    Designed to integrate as a DirichletStacker expert via ``predict_proba()``.
    """

    def __init__(self, config: EquitiesTFTConfig | None = None) -> None:
        _check_torch()
        self._config = config or EquitiesTFTConfig()
        # Force CPU — MPS kernel-launch overhead is 10-100x slower for
        # small batches (batch_size<=512, seq_length=1). See post-mortem.
        self._device = torch.device("cpu")
        self._net = _TemporalFusionNetwork(
            static_dim=self._config.static_dim,
            temporal_dim=self._config.temporal_dim,
            hidden_dim=self._config.hidden_dim,
            n_heads=self._config.n_heads,
            n_temporal_layers=self._config.n_temporal_layers,
            dropout=self._config.dropout,
        ).to(self._device)
        self._fitted = False

    @property
    def config(self) -> EquitiesTFTConfig:
        return self._config

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def fit(
        self,
        static_features: np.ndarray,
        temporal_features: np.ndarray,
        labels: np.ndarray,
        *,
        val_fraction: float = 0.15,
    ) -> dict[str, list[float]]:
        """Train the model on the provided dataset.

        Args:
            static_features: (N, static_dim) array of static covariates.
            temporal_features: (N, seq_length, temporal_dim) array.
            labels: (N,) binary labels (0 or 1).
            val_fraction: Fraction of data held out for early stopping.

        Returns:
            Dict with ``"train_loss"`` and ``"val_loss"`` per-epoch lists.
        """
        _check_torch()
        cfg = self._config
        n = len(labels)

        # Train / val split (chronological — last val_fraction as val)
        n_val = max(1, int(n * val_fraction))
        n_train = n - n_val

        dev = self._device
        s_train = torch.from_numpy(static_features[:n_train].astype(np.float32)).to(dev)
        t_train = torch.from_numpy(temporal_features[:n_train].astype(np.float32)).to(dev)
        y_train = torch.from_numpy(labels[:n_train].astype(np.float32)).unsqueeze(-1).to(dev)

        s_val = torch.from_numpy(static_features[n_train:].astype(np.float32)).to(dev)
        t_val = torch.from_numpy(temporal_features[n_train:].astype(np.float32)).to(dev)
        y_val = torch.from_numpy(labels[n_train:].astype(np.float32)).unsqueeze(-1).to(dev)

        # NaN -> 0
        s_train = torch.nan_to_num(s_train, nan=0.0)
        t_train = torch.nan_to_num(t_train, nan=0.0)
        s_val = torch.nan_to_num(s_val, nan=0.0)
        t_val = torch.nan_to_num(t_val, nan=0.0)

        optimizer = torch.optim.Adam(
            self._net.parameters(),
            lr=cfg.learning_rate,
        )
        loss_fn = nn.BCELoss()

        history: dict[str, list[float]] = {"train_loss": [], "val_loss": []}
        best_val = float("inf")
        patience_counter = 0

        for epoch in range(cfg.n_epochs):
            # --- Training ---
            self._net.train()
            epoch_loss_acc = torch.tensor(0.0, device=dev)
            n_batches = 0

            indices = torch.randperm(n_train, device=dev)
            for start in range(0, n_train, cfg.batch_size):
                idx = indices[start : start + cfg.batch_size]
                sb, tb, yb = s_train[idx], t_train[idx], y_train[idx]

                optimizer.zero_grad()
                pred = self._net(sb, tb)
                loss = loss_fn(pred, yb)
                loss.backward()
                optimizer.step()

                epoch_loss_acc += loss.detach()  # stay on-device, no sync
                n_batches += 1

            avg_train = float(epoch_loss_acc.item()) / max(n_batches, 1)  # 1 sync/epoch
            history["train_loss"].append(avg_train)

            # --- Validation ---
            self._net.eval()
            with torch.no_grad():
                val_pred = self._net(s_val, t_val)
                val_loss = loss_fn(val_pred, y_val).item()
            history["val_loss"].append(val_loss)

            # Early stopping
            if val_loss < best_val:
                best_val = val_loss
                patience_counter = 0
            else:
                patience_counter += 1
                if patience_counter >= cfg.patience:
                    logger.info(
                        "Early stopping at epoch %d (best val_loss=%.4f)",
                        epoch + 1,
                        best_val,
                    )
                    break

        self._fitted = True
        return history

    def predict_proba(
        self,
        static_features: np.ndarray,
        temporal_features: np.ndarray,
    ) -> np.ndarray:
        """Predict probabilities for the given inputs.

        Args:
            static_features: (N, static_dim) or (static_dim,) for single sample.
            temporal_features: (N, seq_length, temporal_dim) or
                (seq_length, temporal_dim) for single sample.

        Returns:
            (N,) array of probabilities in [0, 1].
        """
        _check_torch()
        if not self._fitted:
            msg = "EquitiesTFTModel has not been trained. Call fit() first."
            raise RuntimeError(msg)

        single = static_features.ndim == 1
        if single:
            static_features = static_features[np.newaxis, ...]
            temporal_features = temporal_features[np.newaxis, ...]

        self._net.eval()
        with torch.no_grad():
            s = torch.from_numpy(static_features.astype(np.float32)).to(self._device)
            t = torch.from_numpy(temporal_features.astype(np.float32)).to(self._device)
            s = torch.nan_to_num(s, nan=0.0)
            t = torch.nan_to_num(t, nan=0.0)
            out = self._net(s, t)
            probs = out.squeeze(-1).cpu().numpy()

        return np.asarray(probs)

    def attention_weights(
        self,
        static_features: np.ndarray,
        temporal_features: np.ndarray,
    ) -> np.ndarray:
        """Return attention weight matrix.

        Args:
            static_features: (N, static_dim) array.
            temporal_features: (N, seq_length, temporal_dim) array.

        Returns:
            (N, n_heads, seq_length, seq_length) attention weights.
        """
        _check_torch()
        if not self._fitted:
            msg = "EquitiesTFTModel has not been trained. Call fit() first."
            raise RuntimeError(msg)

        single = static_features.ndim == 1
        if single:
            static_features = static_features[np.newaxis, ...]
            temporal_features = temporal_features[np.newaxis, ...]

        self._net.eval()
        with torch.no_grad():
            s = torch.from_numpy(static_features.astype(np.float32)).to(self._device)
            t = torch.from_numpy(temporal_features.astype(np.float32)).to(self._device)
            s = torch.nan_to_num(s, nan=0.0)
            t = torch.nan_to_num(t, nan=0.0)
            weights = self._net.get_attention_weights(s, t).cpu().numpy()

        return np.asarray(weights)

    def save(self, path: str) -> None:
        """Save model weights and config to *path* directory."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            **asdict(self._config),
            "fitted": self._fitted,
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "equities_tft.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> EquitiesTFTModel:
        """Load a saved model from *path* directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "equities_tft.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"equities_tft checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and equities_tft.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        fitted = meta.pop("fitted", True)
        config = EquitiesTFTConfig(
            **{k: v for k, v in meta.items() if k in EquitiesTFTConfig.__dataclass_fields__}
        )
        model = cls(config=config)
        model._net.load_state_dict(
            torch.load(
                weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        model._fitted = fitted
        return model

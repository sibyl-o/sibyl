"""Transformer-XL with segment-level recurrence for time series.

Memory mechanism carries context across lookback windows, enabling
modeling of long-range temporal dependencies that exceed a single
segment length.

Based on: Dai et al. 2019 "Transformer-XL: Attentive Language Models
Beyond a Fixed-Length Context".

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_checkpoint_save, sha256_file
from sibyl.learning.sequence_expert import SequenceExpert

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
        raise ImportError(
            "TransformerXLExpert requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


def _get_device() -> Any:
    """Get device, preferring centralized DeviceManager."""
    try:
        from sibyl.learning.device import get_device

        return get_device()
    except Exception:
        if torch is not None and torch.cuda.is_available():
            return torch.device("cuda")
        return torch.device("cpu") if torch is not None else "cpu"


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class TransformerXLConfig:
    """Configuration for Transformer-XL model."""

    lookback: int = 30
    d_model: int = 64
    n_heads: int = 4
    n_layers: int = 2
    d_ff: int = 128
    memory_length: int = 30  # previous segment context length
    dropout: float = 0.1
    n_epochs: int = 50
    batch_size: int = 32
    lr: float = 1e-3


# ---------------------------------------------------------------------------
# Relative positional encoding (sinusoidal, NOT absolute)
# ---------------------------------------------------------------------------


class _RelativePositionalEncoding(_BaseModule):  # type: ignore[valid-type, misc]
    """Sinusoidal relative positional encoding.

    Generates encoding vectors based on relative distances rather than
    absolute positions, matching the Transformer-XL formulation.

    Parameters
    ----------
    d_model : int
        Encoding dimension (must match model hidden dimension).
    max_len : int
        Maximum relative distance to encode.
    """

    def __init__(self, d_model: int, max_len: int = 512) -> None:
        _check_torch()
        super().__init__()
        pe = torch.zeros(max_len, d_model)
        position = torch.arange(0, max_len, dtype=torch.float).unsqueeze(1)
        div_term = torch.exp(
            torch.arange(0, d_model, 2, dtype=torch.float) * (-math.log(10000.0) / d_model)
        )
        pe[:, 0::2] = torch.sin(position * div_term)
        pe[:, 1::2] = torch.cos(position * div_term)
        # Register as buffer: (max_len, d_model)
        self.register_buffer("pe", pe)

    def forward(self, seq_len: int) -> torch.Tensor:
        """Return positional encodings for relative distances up to *seq_len*.

        Returns
        -------
        torch.Tensor
            Shape ``(seq_len, d_model)``.
        """
        return self.pe[:seq_len]  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Single Transformer-XL layer
# ---------------------------------------------------------------------------


class _TransformerXLLayer(_BaseModule):  # type: ignore[valid-type, misc]
    """Single Transformer-XL layer with segment-level memory.

    Pre-LayerNorm layout:
      1. Norm → multi-head attention over [memory; current] with relative
         positional bias → residual
      2. Norm → FFN (Linear→GELU→Dropout→Linear) → residual

    Parameters
    ----------
    config : TransformerXLConfig
        Model configuration.
    """

    def __init__(self, config: TransformerXLConfig) -> None:
        _check_torch()
        super().__init__()
        d = config.d_model
        self.n_heads = config.n_heads
        self.d_head = d // config.n_heads

        # Attention projections
        self.q_proj = nn.Linear(d, d, bias=False)
        self.k_proj = nn.Linear(d, d, bias=False)
        self.v_proj = nn.Linear(d, d, bias=False)
        self.out_proj = nn.Linear(d, d, bias=False)

        # Relative position bias projection
        self.r_proj = nn.Linear(d, d, bias=False)

        # Pre-LayerNorm
        self.norm1 = nn.LayerNorm(d)
        self.norm2 = nn.LayerNorm(d)

        # FFN
        self.ffn = nn.Sequential(
            nn.Linear(d, config.d_ff),
            nn.GELU(),
            nn.Dropout(config.dropout),
            nn.Linear(config.d_ff, d),
        )

        self.attn_drop = nn.Dropout(config.dropout)
        self.ffn_drop = nn.Dropout(config.dropout)
        self.memory_length = config.memory_length

    def forward(
        self,
        h: torch.Tensor,
        memory: torch.Tensor | None,
        pos_enc: _RelativePositionalEncoding,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """Forward pass with optional memory from previous segment.

        Parameters
        ----------
        h : torch.Tensor
            Current segment hidden states ``(B, L, D)``.
        memory : torch.Tensor or None
            Previous segment's hidden states ``(B, M, D)``, detached.
        pos_enc : _RelativePositionalEncoding
            Module providing sinusoidal relative encodings.

        Returns
        -------
        tuple[torch.Tensor, torch.Tensor]
            Updated hidden states ``(B, L, D)`` and new memory ``(B, L, D)``.
        """
        B, L, D = h.shape

        # Save current hidden for next segment's memory (before attention)
        new_memory = h.detach()

        # Concatenate memory with current: [mem; h] along seq dim
        if memory is not None:
            cat = torch.cat([memory, h], dim=1)  # (B, M+L, D)
        else:
            cat = h  # (B, L, D)

        total_len = cat.shape[1]

        # --- Pre-norm multi-head attention ---
        h_norm = self.norm1(h)
        cat_norm = self.norm1(cat)

        Q = self.q_proj(h_norm)  # (B, L, D)
        K = self.k_proj(cat_norm)  # (B, total_len, D)
        V = self.v_proj(cat_norm)  # (B, total_len, D)

        # Reshape for multi-head: (B, n_heads, seq_len, d_head)
        Q = Q.view(B, L, self.n_heads, self.d_head).transpose(1, 2)
        K = K.view(B, total_len, self.n_heads, self.d_head).transpose(1, 2)
        V = V.view(B, total_len, self.n_heads, self.d_head).transpose(1, 2)

        # Content-based attention scores
        content_score = torch.matmul(Q, K.transpose(-2, -1))  # (B, H, L, total_len)

        # Relative positional bias
        r = pos_enc(total_len)  # (total_len, D)
        r = self.r_proj(r)  # (total_len, D)
        r = r.view(total_len, self.n_heads, self.d_head).permute(1, 2, 0)  # (H, d_head, total_len)
        pos_score = torch.matmul(Q, r)  # (B, H, L, total_len)

        # Combine and scale
        scale = math.sqrt(self.d_head)
        attn_weights = (content_score + pos_score) / scale

        attn_weights = F.softmax(attn_weights, dim=-1)
        attn_weights = self.attn_drop(attn_weights)

        attn_out = torch.matmul(attn_weights, V)  # (B, H, L, d_head)
        attn_out = attn_out.transpose(1, 2).contiguous().view(B, L, D)  # (B, L, D)
        attn_out = self.out_proj(attn_out)

        # Residual
        h = h + attn_out

        # --- Pre-norm FFN ---
        ffn_out = self.ffn(self.norm2(h))
        ffn_out = self.ffn_drop(ffn_out)
        h = h + ffn_out

        return h, new_memory


# ---------------------------------------------------------------------------
# Full Transformer-XL network
# ---------------------------------------------------------------------------


class _TransformerXLNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Full Transformer-XL: input proj -> N layers with memory -> output head.

    Input: ``(B, L, F)`` -> probability ``(B, 1)`` + new memory list.

    Parameters
    ----------
    input_dim : int
        Number of input features per timestep.
    config : TransformerXLConfig
        Model configuration.
    """

    def __init__(self, input_dim: int, config: TransformerXLConfig) -> None:
        _check_torch()
        super().__init__()
        self.config = config

        self.input_proj = nn.Linear(input_dim, config.d_model)
        self.layers = nn.ModuleList([_TransformerXLLayer(config) for _ in range(config.n_layers)])
        self.pos_enc = _RelativePositionalEncoding(
            config.d_model, max_len=config.lookback + config.memory_length + 64
        )
        self.output_head = nn.Sequential(
            nn.LayerNorm(config.d_model),
            nn.Linear(config.d_model, 1),
            nn.Sigmoid(),
        )

    def forward(
        self, x: torch.Tensor, memory: list[torch.Tensor] | None = None
    ) -> tuple[torch.Tensor, list[torch.Tensor]]:
        """Forward pass.

        Parameters
        ----------
        x : torch.Tensor
            Input features ``(B, L, F)``.
        memory : list[torch.Tensor] or None
            Per-layer memory from previous segment.

        Returns
        -------
        tuple[torch.Tensor, list[torch.Tensor]]
            Probability ``(B, 1)`` and list of new per-layer memories.
        """
        h = self.input_proj(x)  # (B, L, d_model)
        new_memory: list[torch.Tensor] = []

        for i, layer in enumerate(self.layers):
            mem = memory[i] if memory is not None and i < len(memory) else None
            h, mem_out = layer(h, mem, self.pos_enc)
            new_memory.append(mem_out.detach())

        # Use last timestep for classification
        out = self.output_head(h[:, -1, :])  # (B, 1)
        return out, new_memory


# ---------------------------------------------------------------------------
# Public expert interface
# ---------------------------------------------------------------------------


class TransformerXLExpert(SequenceExpert):
    """Transformer-XL expert for time series probability prediction.

    Implements the standard Sibyl DL expert interface: ``predict_proba``,
    ``predict_single``, ``is_fitted``, ``save``, ``load``.

    Parameters
    ----------
    input_dim : int
        Number of features per timestep.
    config : TransformerXLConfig or None
        Model configuration. Defaults are used if *None*.
    """

    def __init__(
        self,
        input_dim: int,
        config: TransformerXLConfig | None = None,
    ) -> None:
        _check_torch()
        self.config = config or TransformerXLConfig()
        self.input_dim = input_dim

        self._net = _TransformerXLNetwork(input_dim, self.config)
        self._device = _get_device()
        self._fitted = False

    @property
    def is_fitted(self) -> bool:
        """Whether the model has been trained."""
        return self._fitted

    @property
    def lookback(self) -> int:
        """Number of timesteps per input sequence."""
        return self.config.lookback

    # ---- Training ----------------------------------------------------------

    def fit(self, X: np.ndarray, y: np.ndarray) -> list[float]:
        """Train on sequences.

        Parameters
        ----------
        X : np.ndarray
            Feature sequences ``(N, L, F)``.
        y : np.ndarray
            Binary labels ``(N,)``.

        Returns
        -------
        list[float]
            Per-epoch training losses.
        """
        _check_torch()
        from torch.utils.data import DataLoader, TensorDataset

        device = self._device
        self._net.to(device)

        X_t = torch.nan_to_num(torch.from_numpy(X.astype(np.float32)), nan=0.0).to(device)
        y_t = torch.from_numpy(y.astype(np.float32)).to(device)

        dataset = TensorDataset(X_t, y_t)
        loader = DataLoader(dataset, batch_size=self.config.batch_size, shuffle=True)

        optimizer = torch.optim.Adam(self._net.parameters(), lr=self.config.lr)
        criterion = nn.BCELoss()

        losses: list[float] = []
        self._net.train()

        for epoch in range(self.config.n_epochs):
            epoch_loss = 0.0
            n_batches = 0

            for xb, yb in loader:
                optimizer.zero_grad()
                pred, _ = self._net(xb, memory=None)
                loss = criterion(pred.squeeze(-1), yb)
                loss.backward()
                # Gradient clipping for training stability
                torch.nn.utils.clip_grad_norm_(self._net.parameters(), max_norm=1.0)
                optimizer.step()
                epoch_loss += loss.item()
                n_batches += 1

            avg_loss = epoch_loss / max(n_batches, 1)
            losses.append(avg_loss)

            if (epoch + 1) % 10 == 0:
                logger.info(
                    "TransformerXL epoch %d/%d: loss=%.4f",
                    epoch + 1,
                    self.config.n_epochs,
                    avg_loss,
                )

        self._fitted = True
        self._net.eval()
        # Keep model on training device — predict_proba will use self._device
        return losses

    # ---- Prediction --------------------------------------------------------

    def predict_proba(self, X_seq: np.ndarray) -> float | np.ndarray:
        """Predict probability from feature sequences.

        Threads memory across sequential batches to exercise the
        Transformer-XL recurrence mechanism. Batches are processed in
        order (no shuffling) so that memory from segment N is fed into
        segment N+1.

        Parameters
        ----------
        X_seq : np.ndarray
            Shape ``(batch, lookback, features)`` or ``(lookback, features)``.

        Returns
        -------
        float or np.ndarray
            Scalar for single sample, ``(batch,)`` array for batch.
        """
        _check_torch()
        from torch.utils.data import DataLoader, TensorDataset

        if not self._fitted:
            raise RuntimeError("TransformerXLExpert has not been trained. Call fit() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]

        device = self._device
        self._net.to(device)
        self._net.eval()
        x_all = torch.nan_to_num(torch.from_numpy(X_seq.astype(np.float32)), nan=0.0)

        # Process in sequential batches to thread memory across segments.
        # Memory state (hidden/cell for recurrent layers) is passed between
        # batches to maintain temporal continuity. This is critical for
        # TransformerXL-style models that use segment-level recurrence.
        # Note: memory is NOT transferred across separate predict() calls —
        # each call starts fresh. This is by design: predictions should be
        # independent given the input sequence.
        dataset = TensorDataset(x_all)
        # shuffle=False preserves sequence order for recurrence
        loader = DataLoader(dataset, batch_size=self.config.batch_size, shuffle=False)

        all_probs = []
        memory: list[torch.Tensor] | None = None

        with torch.no_grad():
            for (xb,) in loader:
                xb = xb.to(device)
                probs, memory = self._net(xb, memory=memory)
                all_probs.append(probs.squeeze(-1).cpu())

        probs_arr = torch.cat(all_probs).numpy()
        return float(probs_arr[0]) if single else probs_arr

    def predict_single(self, X_seq: np.ndarray) -> float:
        """Predict a single probability from ``(lookback, features)`` array."""
        prob = self.predict_proba(X_seq)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    # ---- Persistence -------------------------------------------------------

    def save(self, path: str) -> None:
        """Save model to directory."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        meta = {
            "input_dim": self.input_dim,
            "fitted": self._fitted,
            **asdict(self.config),
        }
        # Config committed FIRST (carrying the staged weights' hash), weights
        # renamed LAST: every crash state is consistent or fails loud at load.
        atomic_checkpoint_save(
            self._net.state_dict(), save_dir / "transformer_xl.pt", meta, save_dir / "config.json"
        )

    @classmethod
    def load(cls, path: str) -> TransformerXLExpert:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "transformer_xl.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = sha256_file(weights_path)
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"transformer_xl checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and transformer_xl.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        config = TransformerXLConfig(
            lookback=meta.get("lookback", 30),
            d_model=meta.get("d_model", 64),
            n_heads=meta.get("n_heads", 4),
            n_layers=meta.get("n_layers", 2),
            d_ff=meta.get("d_ff", 128),
            memory_length=meta.get("memory_length", 30),
            dropout=meta.get("dropout", 0.1),
            n_epochs=meta.get("n_epochs", 50),
            batch_size=meta.get("batch_size", 32),
            lr=meta.get("lr", 1e-3),
        )
        expert = cls(input_dim=meta["input_dim"], config=config)
        expert._net.load_state_dict(
            torch.load(
                weights_path,
                weights_only=True,
                map_location="cpu",
            ),
        )
        expert._fitted = meta.get("fitted", True)
        return expert

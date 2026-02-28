"""Simplified Temporal Fusion Transformer for crypto probability prediction.

Architecture: LSTM encoder → multi-head self-attention → output head (sigmoid).
~500K parameters, designed to train on the crypto dataset in <10 min on CPU.

The model operates on sequences of feature vectors over a lookback window,
capturing temporal patterns (momentum regimes, volatility clustering) that
XGBoost's IID treatment misses.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, and TabPFN.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

try:
    import torch
    import torch.nn as nn
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "TFTCryptoModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


class _TFTNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """LSTM encoder → multi-head attention → binary output head."""

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, hidden_dim)
        self.lstm = nn.LSTM(
            hidden_dim, hidden_dim, num_layers=n_layers,
            batch_first=True, dropout=dropout if n_layers > 1 else 0,
        )
        self.attention = nn.MultiheadAttention(
            hidden_dim, n_heads, dropout=dropout, batch_first=True,
        )
        self.norm = nn.LayerNorm(hidden_dim)
        self.output_head = nn.Sequential(
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim // 2, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass: (batch, lookback, features) → (batch, 1) probabilities."""
        # Project input features to hidden dim
        h = self.input_proj(x)  # (B, L, H)

        # LSTM encoding
        lstm_out, _ = self.lstm(h)  # (B, L, H)

        # Self-attention over LSTM outputs
        attn_out, _ = self.attention(lstm_out, lstm_out, lstm_out)
        attn_out = self.norm(lstm_out + attn_out)  # residual + norm

        # Use last time step's representation for prediction
        last = attn_out[:, -1, :]  # (B, H)
        out: torch.Tensor = self.output_head(last)  # (B, 1)
        return out


class TFTCryptoModel:
    """Temporal Fusion Transformer for crypto probability prediction.

    Input: (batch, lookback, features) sequence of feature vectors
    Output: P(event) as a single probability

    Designed to integrate as a DirichletStacker expert via predict_proba().
    """

    def __init__(
        self,
        input_dim: int,
        lookback: int = 30,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self.lookback = lookback
        self.hidden_dim = hidden_dim
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.dropout = dropout

        self._net = _TFTNetwork(
            input_dim=input_dim,
            hidden_dim=hidden_dim,
            n_heads=n_heads,
            n_layers=n_layers,
            dropout=dropout,
        )
        self._fitted = False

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
            raise RuntimeError("TFTCryptoModel has not been trained. Call train() first.")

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

        torch.save(self._net.state_dict(), save_dir / "tft_model.pt")

        meta = {
            "input_dim": self.input_dim,
            "lookback": self.lookback,
            "hidden_dim": self.hidden_dim,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "dropout": self.dropout,
            "fitted": self._fitted,
        }
        (save_dir / "config.json").write_text(json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> TFTCryptoModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())

        model = cls(
            input_dim=meta["input_dim"],
            lookback=meta["lookback"],
            hidden_dim=meta.get("hidden_dim", 64),
            n_heads=meta.get("n_heads", 4),
            n_layers=meta.get("n_layers", 2),
            dropout=meta.get("dropout", 0.1),
        )
        model._net.load_state_dict(
            torch.load(load_dir / "tft_model.pt", weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        return model

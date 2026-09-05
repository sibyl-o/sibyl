"""iTransformer for crypto binary prediction (DirichletStacker expert).

Architecture (Liu et al. 2024, ICLR): inverts the standard transformer by
treating each *feature* as a token whose content is its entire time-series
(lookback window).  Self-attention captures cross-feature correlations
(e.g. volatility ↔ volume ↔ sentiment) rather than temporal patterns.

Input: ``(batch, lookback, n_features)`` → transpose to
``(batch, n_features, lookback)`` → per-feature linear projection →
``TransformerEncoder`` over feature tokens → mean-pool → sigmoid → P(YES).

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, TabPFN, TFT, ChronosLite, PatchTST, and Mamba.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

import numpy as np

from sibyl.atomic_io import CheckpointIntegrityError, atomic_torch_save, atomic_write_text
from sibyl.learning.sequence_expert import SequenceExpert, SequenceNormalizer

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
        raise ImportError(
            "ITransformerModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


class _ITransformerNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Inverted transformer: self-attention over feature tokens.

    Each feature's time-series ``(lookback,)`` is projected to a ``d_model``
    token via a shared linear layer.  Learnable positional encoding is added
    over the feature dimension.  A standard ``TransformerEncoder`` captures
    cross-feature interactions.  Mean-pooling and a two-layer head produce
    a scalar probability.
    """

    def __init__(
        self,
        input_dim: int,
        lookback: int = 24,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        d_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        super().__init__()
        self.input_dim = input_dim
        self.lookback = lookback
        self.d_model = d_model

        # Project each feature's time-series (length lookback) → d_model
        self.token_embed = nn.Linear(lookback, d_model)

        # Learnable positional encoding over the feature dimension
        self.pos_embed = nn.Parameter(torch.zeros(1, input_dim, d_model))
        nn.init.trunc_normal_(self.pos_embed, std=0.02)

        # TransformerEncoder over feature tokens
        encoder_layer = nn.TransformerEncoderLayer(
            d_model=d_model,
            nhead=n_heads,
            dim_feedforward=d_ff,
            dropout=dropout,
            batch_first=True,
            activation="gelu",
        )
        self.encoder = nn.TransformerEncoder(encoder_layer, num_layers=n_layers)

        # Binary output head
        self.head = nn.Sequential(
            nn.Linear(d_model, d_model // 2),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(d_model // 2, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """``(B, L, F) → (B, 1)`` probabilities."""
        B, L, F = x.shape

        # Pad or truncate to self.lookback
        if L < self.lookback:
            x = torch_F.pad(x, (0, 0, self.lookback - L, 0))  # pad time at front
        elif L > self.lookback:
            x = x[:, -self.lookback :, :]

        # Invert: (B, F, L) — each feature's full time-series is one token
        x = x.transpose(1, 2)

        # Project to d_model: (B, F, d_model)
        x = self.token_embed(x) + self.pos_embed

        # Self-attention over feature tokens: (B, F, d_model)
        x = self.encoder(x)

        # Mean-pool over feature dimension: (B, d_model)
        x = x.mean(dim=1)

        # Binary output: (B, 1)
        return self.head(x)  # type: ignore[no-any-return]


class ITransformerModel(SequenceExpert):
    """iTransformer wrapper for DirichletStacker integration.

    Provides the same interface as ``PatchTSTModel`` / ``MambaModel``:
    ``__init__``, ``is_fitted``, ``predict_proba``, ``predict_single``,
    ``save``, ``load``.

    Parameters
    ----------
    input_dim : int
        Number of features (F).
    lookback : int
        Length of the time-series window (L).  Default 24 (24h of 1h bars).
    d_model, n_heads, n_layers, d_ff, dropout : model hyperparameters.
    """

    def __init__(
        self,
        input_dim: int = 97,
        lookback: int = 24,
        d_model: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        d_ff: int = 128,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self._lookback = lookback
        self.d_model = d_model
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.d_ff = d_ff
        self.dropout = dropout

        self._net = _ITransformerNetwork(
            input_dim=input_dim,
            lookback=lookback,
            d_model=d_model,
            n_heads=n_heads,
            n_layers=n_layers,
            d_ff=d_ff,
            dropout=dropout,
        )
        self._fitted = False
        self._normalizer: SequenceNormalizer | None = None

    @property
    def lookback(self) -> int:
        return self._lookback

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    def predict_proba(self, X_seq: np.ndarray) -> np.ndarray | float:
        """Predict P(YES) for one or many sequences.

        Parameters
        ----------
        X_seq : ndarray
            Shape ``(lookback, features)`` for a single sample, or
            ``(batch, lookback, features)`` for a batch.

        Returns
        -------
        float or ndarray
            Probabilities in ``[0, 1]``.
        """
        _check_torch()
        if not self._fitted:
            raise RuntimeError("ITransformerModel not trained. Call train() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]

        X_in = X_seq.astype(np.float32)
        if self._normalizer is not None:
            X_in = self._normalizer.transform(X_in)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_in)
            x = torch.nan_to_num(x, nan=0.0)
            probs = self._net(x).squeeze(-1).cpu().numpy()

        return float(probs[0]) if single else probs

    def predict_single(self, feature_sequence: np.ndarray) -> float:
        """Convenience wrapper for DirichletStacker integration."""
        prob = self.predict_proba(feature_sequence)
        if isinstance(prob, np.ndarray):
            return float(prob.item())
        return float(prob)

    def save(self, path: str) -> None:
        """Save weights + config.json to a directory."""
        _check_torch()
        save_dir = Path(path)
        save_dir.mkdir(parents=True, exist_ok=True)

        weights_sha256 = atomic_torch_save(
            self._net.state_dict(), save_dir / "itransformer_model.pt"
        )

        meta = {
            "input_dim": self.input_dim,
            "lookback": self._lookback,
            "d_model": self.d_model,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "d_ff": self.d_ff,
            "dropout": self.dropout,
            "fitted": self._fitted,
            "normalizer": self._normalizer.to_dict() if self._normalizer is not None else None,
            "weights_sha256": weights_sha256,
        }
        # config.json written LAST, after the weights are durably in place — it is the
        # commit marker: a reader that sees it also sees the weights it hashes.
        atomic_write_text(save_dir / "config.json", json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> ITransformerModel:
        """Load from a directory containing ``config.json`` + ``.pt`` file."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "itransformer_model.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"itransformer checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and itransformer_model.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        model = cls(
            input_dim=meta["input_dim"],
            lookback=meta.get("lookback", 24),
            d_model=meta.get("d_model", 64),
            n_heads=meta.get("n_heads", 4),
            n_layers=meta.get("n_layers", 2),
            d_ff=meta.get("d_ff", 128),
            dropout=meta.get("dropout", 0.1),
        )
        model._net.load_state_dict(
            torch.load(load_dir / "itransformer_model.pt", weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        model._normalizer = SequenceNormalizer.from_dict(meta.get("normalizer"))
        return model

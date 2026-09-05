"""Temporal Fusion Transformer for crypto probability prediction.

V1 architecture: LSTM encoder → multi-head self-attention → output head (sigmoid).
V2 additions (Lim et al. 2021): GRN variable selection, multi-horizon heads,
quantile regression.  All V2 features are opt-in; default behaviour is unchanged.

~500K parameters (V1), designed to train on the crypto dataset in <10 min on CPU.

The model operates on sequences of feature vectors over a lookback window,
capturing temporal patterns (momentum regimes, volatility clustering) that
XGBoost's IID treatment misses.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, and TabPFN.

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
    import torch.nn.functional as F
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "TFTCryptoModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


class _GRN(_BaseModule):  # type: ignore[valid-type, misc]
    """Gated Residual Network (Lim et al. 2021).

    Architecture: input -> Linear -> ELU -> Linear -> Dropout -> GLU gate + skip -> LayerNorm
    Optional context input is added before the first linear.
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
        self.fc2 = nn.Linear(hidden_dim, output_dim * 2)  # *2 for GLU
        self.skip = nn.Linear(input_dim, output_dim) if input_dim != output_dim else None
        self.norm = nn.LayerNorm(output_dim)
        self.dropout = nn.Dropout(dropout)

    def forward(self, x: torch.Tensor, context: torch.Tensor | None = None) -> torch.Tensor:
        """x: (..., input_dim), context: (..., context_dim) -> (..., output_dim)."""
        if context is not None:
            inp = torch.cat([x, context.expand_as(x[..., : context.size(-1)])], dim=-1)
        else:
            inp = x

        h = F.elu(self.fc1(inp))
        h = self.dropout(self.fc2(h))

        # GLU gate: split into value and gate
        h1, h2 = h.chunk(2, dim=-1)
        h = h1 * torch.sigmoid(h2)

        # Skip connection
        skip = self.skip(x) if self.skip is not None else x
        return self.norm(h + skip)  # type: ignore[no-any-return]


class _VariableSelectionNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Variable Selection Network -- learned sparse feature weights.

    Per-feature GRN -> softmax -> weighted sum of feature embeddings.
    Provides interpretable feature importance scores.
    """

    def __init__(
        self,
        n_features: int,
        hidden_dim: int,
        dropout: float = 0.1,
        context_dim: int = 0,
    ) -> None:
        super().__init__()
        # Per-feature GRN for transformed embeddings
        self.feature_grns = nn.ModuleList(
            [_GRN(1, hidden_dim, hidden_dim, dropout) for _ in range(n_features)]
        )
        # Flattened GRN for variable selection weights
        self.selection_grn = _GRN(
            n_features * hidden_dim,
            hidden_dim,
            n_features,
            dropout,
            context_dim,
        )
        self.n_features = n_features

    def forward(
        self,
        x: torch.Tensor,
        context: torch.Tensor | None = None,
    ) -> tuple[torch.Tensor, torch.Tensor]:
        """x: (B, L, F) -> (B, L, H), selection_weights: (B, L, F)."""
        # Transform each feature through its own GRN
        transformed = []
        for i in range(self.n_features):
            feat = x[..., i : i + 1]  # (B, L, 1)
            transformed.append(self.feature_grns[i](feat))

        transformed_stack = torch.stack(transformed, dim=2)  # (B, L, F, H)

        # Compute selection weights
        B, L = x.shape[0], x.shape[1]
        flat = transformed_stack.reshape(B, L, -1)  # (B, L, F*H)
        weights = F.softmax(self.selection_grn(flat, context), dim=-1)  # (B, L, F)

        # Weighted sum
        selected = (transformed_stack * weights.unsqueeze(-1)).sum(dim=2)  # (B, L, H)
        return selected, weights


class _TFTNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """LSTM encoder → multi-head attention → binary output head."""

    def __init__(
        self,
        input_dim: int,
        hidden_dim: int = 64,
        n_heads: int = 4,
        n_layers: int = 2,
        dropout: float = 0.1,
        *,
        use_variable_selection: bool = False,
        multi_horizon: bool = False,
        use_quantiles: bool = False,
    ) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, hidden_dim)
        self.lstm = nn.LSTM(
            hidden_dim,
            hidden_dim,
            num_layers=n_layers,
            batch_first=True,
            dropout=dropout if n_layers > 1 else 0,
        )
        self.attention = nn.MultiheadAttention(
            hidden_dim,
            n_heads,
            dropout=dropout,
            batch_first=True,
        )
        self.norm = nn.LayerNorm(hidden_dim)
        self.output_head = nn.Sequential(
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim // 2, 1),
            nn.Sigmoid(),
        )

        # --- V2 additions: GRN variable selection (Lim et al. 2021) ---
        self.use_variable_selection = use_variable_selection
        if use_variable_selection:
            self.vsn = _VariableSelectionNetwork(
                n_features=input_dim,
                hidden_dim=hidden_dim,
                dropout=dropout,
            )

        # --- V2: Multi-horizon heads ---
        self.multi_horizon = multi_horizon
        if multi_horizon:
            self.horizon_heads = nn.ModuleDict(
                {
                    "1d": nn.Linear(hidden_dim, 1),
                    "3d": nn.Linear(hidden_dim, 1),
                    "7d": nn.Linear(hidden_dim, 1),
                }
            )

        # --- V2: Quantile regression ---
        self.use_quantiles = use_quantiles
        if use_quantiles:
            self.quantile_head = nn.Linear(hidden_dim, 3)  # 0.1, 0.5, 0.9

        # Cache for variable selection weights (set during forward pass)
        self._cached_var_weights: torch.Tensor | None = None

    def forward(self, x: torch.Tensor) -> torch.Tensor | dict[str, torch.Tensor]:
        """Forward pass: (batch, lookback, features) -> (batch, 1) probabilities.

        When V2 features are active and the network is in training mode,
        returns a dict with ``"probability"`` and optional auxiliary keys
        (``"horizon_1d"``, ``"horizon_3d"``, ``"horizon_7d"``, ``"quantiles"``,
        ``"var_weights"``).  In eval mode (or with no V2 flags), returns the
        plain ``(B, 1)`` tensor for backward compatibility.
        """
        # Variable selection or plain projection
        var_weights: torch.Tensor | None = None
        if self.use_variable_selection:
            h, var_weights = self.vsn(x)
            # vsn output is already (B, L, hidden_dim)
            self._cached_var_weights = var_weights.detach()
        else:
            h = self.input_proj(x)  # (B, L, H)

        # LSTM encoding
        lstm_out, _ = self.lstm(h)  # (B, L, H)

        # Self-attention over LSTM outputs
        attn_out, _ = self.attention(lstm_out, lstm_out, lstm_out)
        attn_out = self.norm(lstm_out + attn_out)  # residual + norm

        # Use last time step's representation for prediction
        last = attn_out[:, -1, :]  # (B, H)
        prob: torch.Tensor = self.output_head(last)  # (B, 1)

        # --- V2 auxiliary outputs (training mode only for horizons) ---
        has_v2 = self.multi_horizon or self.use_quantiles or self.use_variable_selection
        if not has_v2 or not self.training:
            return prob

        result: dict[str, torch.Tensor] = {"probability": prob}

        if self.multi_horizon:
            result["horizon_1d"] = torch.sigmoid(self.horizon_heads["1d"](last))
            result["horizon_3d"] = torch.sigmoid(self.horizon_heads["3d"](last))
            result["horizon_7d"] = torch.sigmoid(self.horizon_heads["7d"](last))

        if self.use_quantiles:
            result["quantiles"] = self.quantile_head(last)  # (B, 3)

        if var_weights is not None:
            result["var_weights"] = var_weights

        return result


class TFTCryptoModel(SequenceExpert):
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
        *,
        use_variable_selection: bool = False,
        multi_horizon: bool = False,
        use_quantiles: bool = False,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self._lookback = lookback
        self.hidden_dim = hidden_dim
        self.n_heads = n_heads
        self.n_layers = n_layers
        self.dropout = dropout
        self.use_variable_selection = use_variable_selection
        self.multi_horizon = multi_horizon
        self.use_quantiles = use_quantiles

        self._net = _TFTNetwork(
            input_dim=input_dim,
            hidden_dim=hidden_dim,
            n_heads=n_heads,
            n_layers=n_layers,
            dropout=dropout,
            use_variable_selection=use_variable_selection,
            multi_horizon=multi_horizon,
            use_quantiles=use_quantiles,
        )
        self._fitted = False
        self._last_var_weights: dict[str, float] | None = None
        # Per-feature z-score (fit by trainer, persisted, applied at inference).
        # None = identity for legacy models. See SequenceNormalizer.
        self._normalizer: SequenceNormalizer | None = None

    @property
    def lookback(self) -> int:
        return self._lookback

    @property
    def is_fitted(self) -> bool:
        return self._fitted

    @property
    def variable_importance(self) -> dict[str, float] | None:
        """Return variable selection weights if VSN is active.

        Returns mean selection weight per feature across the last
        prediction batch, or ``None`` if VSN is not enabled.
        """
        return self._last_var_weights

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

        X_in = X_seq.astype(np.float32)
        if self._normalizer is not None:
            X_in = self._normalizer.transform(X_in)

        self._net.eval()
        with torch.no_grad():
            x = torch.from_numpy(X_in)
            x = torch.nan_to_num(x, nan=0.0)
            out = self._net(x)
            # In eval mode, forward always returns the probability tensor
            probs = out.squeeze(-1).cpu().numpy()

        # Capture variable importance from cached VSN weights
        if self.use_variable_selection and self._net._cached_var_weights is not None:
            # Mean across batch and time → (n_features,)
            mean_w = self._net._cached_var_weights.mean(dim=(0, 1)).cpu().numpy()
            self._last_var_weights = {f"feature_{i}": float(w) for i, w in enumerate(mean_w)}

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

        weights_sha256 = atomic_torch_save(self._net.state_dict(), save_dir / "tft_model.pt")

        meta = {
            "input_dim": self.input_dim,
            "lookback": self._lookback,
            "hidden_dim": self.hidden_dim,
            "n_heads": self.n_heads,
            "n_layers": self.n_layers,
            "dropout": self.dropout,
            "fitted": self._fitted,
            "use_variable_selection": self.use_variable_selection,
            "multi_horizon": self.multi_horizon,
            "use_quantiles": self.use_quantiles,
            "normalizer": self._normalizer.to_dict() if self._normalizer is not None else None,
            "weights_sha256": weights_sha256,
        }
        # config.json written LAST, after the weights are durably in place — it is the
        # commit marker: a reader that sees it also sees the weights it hashes.
        atomic_write_text(save_dir / "config.json", json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> TFTCryptoModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "tft_model.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"tft checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and tft_model.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        model = cls(
            input_dim=meta["input_dim"],
            lookback=meta["lookback"],
            hidden_dim=meta.get("hidden_dim", 64),
            n_heads=meta.get("n_heads", 4),
            n_layers=meta.get("n_layers", 2),
            dropout=meta.get("dropout", 0.1),
            use_variable_selection=meta.get("use_variable_selection", False),
            multi_horizon=meta.get("multi_horizon", False),
            use_quantiles=meta.get("use_quantiles", False),
        )
        model._net.load_state_dict(
            torch.load(load_dir / "tft_model.pt", weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        model._normalizer = SequenceNormalizer.from_dict(meta.get("normalizer"))
        return model

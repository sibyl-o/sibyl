"""KAN (Kolmogorov-Arnold Network) for crypto probability prediction.

Architecture: flatten (batch, lookback, features) → KANLinear stack → sigmoid head.
Based on Liu et al. 2024 "KAN: Kolmogorov-Arnold Networks". The Kolmogorov-Arnold
representation theorem guarantees any continuous multivariate function can be
represented as a superposition of univariate functions — KANs operationalize this
by replacing fixed activations with learnable B-spline functions on each edge.

This is a pure PyTorch reimplementation — NOT the ``pykan`` pip package — using
Cox-de Boor recursive B-spline evaluation with a residual SiLU connection for
training stability.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, TabPFN, TFT, PatchTST, Mamba, and iTransformer.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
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

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError("KANModel requires PyTorch. Install with: pip install 'sibyl[deep]'")


@dataclass
class KANConfig:
    """Configuration for KAN model."""

    lookback: int = 30
    grid_size: int = 5
    spline_order: int = 3
    hidden_dims: list[int] = field(default_factory=lambda: [64, 32])
    dropout: float = 0.1


class _KANLinear(_BaseModule):  # type: ignore[valid-type, misc]
    """Single KAN layer: B-spline basis expansion + learnable coefficients + residual SiLU.

    Each weight in a standard linear layer is replaced by a learnable univariate
    function parameterized as a B-spline. The residual SiLU connection stabilizes
    training (prevents dead splines early on).

    Parameters
    ----------
    in_features : int
        Number of input features.
    out_features : int
        Number of output features.
    grid_size : int
        Number of B-spline grid intervals (more = more expressive, slower).
    spline_order : int
        B-spline polynomial order (3 = cubic, most common).
    """

    def __init__(
        self,
        in_features: int,
        out_features: int,
        grid_size: int = 5,
        spline_order: int = 3,
    ) -> None:
        super().__init__()
        self.in_features = in_features
        self.out_features = out_features
        self.grid_size = grid_size
        self.spline_order = spline_order

        # Number of B-spline basis functions = grid_size + spline_order
        n_bases = grid_size + spline_order
        self.n_bases = n_bases

        # Uniform knot vector on [-1, 1], extended by spline_order on each side
        h = 2.0 / grid_size  # grid spacing
        grid = torch.linspace(
            -1.0 - spline_order * h, 1.0 + spline_order * h, grid_size + 2 * spline_order + 1
        )
        self.register_buffer("grid", grid)

        # Learnable spline coefficients: (out_features, in_features, n_bases)
        self.spline_weight = nn.Parameter(
            torch.randn(out_features, in_features, n_bases) * 0.1,
        )

        # Residual SiLU linear path for stability
        self.residual_weight = nn.Parameter(
            torch.randn(out_features, in_features) * (1.0 / in_features**0.5),
        )

    def _b_spline_basis(self, x: torch.Tensor) -> torch.Tensor:
        """Evaluate B-spline basis functions at x using Cox-de Boor recursion.

        Parameters
        ----------
        x : torch.Tensor
            Input values, shape (..., in_features). Values are clamped to [-1, 1].

        Returns
        -------
        torch.Tensor
            Basis values, shape (..., in_features, n_bases).
        """
        x = x.clamp(-1.0, 1.0)
        grid = self.grid  # (n_knots,)

        # x: (..., in_features) -> (..., in_features, 1)
        x = x.unsqueeze(-1)

        # Order 0: indicator functions
        # bases[i] = 1 if grid[i] <= x < grid[i+1], shape (..., in_features, n_intervals)
        n_intervals = len(grid) - 1
        bases = ((x >= grid[:-1]) & (x < grid[1:])).float()

        # Cox-de Boor recursion for orders 1..spline_order
        for k in range(1, self.spline_order + 1):
            # Left term: (x - grid[i]) / (grid[i+k] - grid[i]) * B_{i,k-1}
            left_num = x - grid[: n_intervals - k]
            left_den = grid[k:n_intervals] - grid[: n_intervals - k]
            left_den = left_den.clamp(min=1e-8)
            left = left_num / left_den * bases[..., :-1]

            # Right term: (grid[i+k+1] - x) / (grid[i+k+1] - grid[i+1]) * B_{i+1,k-1}
            right_num = grid[k + 1 : n_intervals + 1] - x
            right_den = grid[k + 1 : n_intervals + 1] - grid[1 : n_intervals - k + 1]
            right_den = right_den.clamp(min=1e-8)
            right = right_num / right_den * bases[..., 1:]

            bases = left + right

        return bases  # type: ignore[no-any-return]  # (..., in_features, n_bases)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """Forward pass: (..., in_features) -> (..., out_features).

        Computes: out = spline_activation(x) + residual_silu(x)
        where spline_activation uses B-spline basis with learnable coefficients.
        """
        # B-spline path: (..., in_features) -> (..., in_features, n_bases)
        bases = self._b_spline_basis(x)

        # Weighted sum of basis functions: (..., in_features, n_bases) @ (out, in, n_bases)^T
        # -> (..., out_features)
        # einsum: (batch, in, bases), (out, in, bases) -> (batch, out)
        spline_out = torch.einsum("...ib,oib->...o", bases, self.spline_weight)

        # Residual SiLU path for training stability
        residual_out = torch.nn.functional.silu(x) @ self.residual_weight.t()

        return spline_out + residual_out


class _KANNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Flatten (batch, lookback, features) → KANLinear stack → sigmoid head."""

    def __init__(
        self,
        input_dim: int,
        lookback: int = 30,
        grid_size: int = 5,
        spline_order: int = 3,
        hidden_dims: list[int] | None = None,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_dim = input_dim
        self.lookback = lookback

        if hidden_dims is None:
            hidden_dims = [64, 32]

        flat_dim = lookback * input_dim
        layers: list[nn.Module] = []

        # KANLinear stack
        prev_dim = flat_dim
        for h_dim in hidden_dims:
            layers.append(
                _KANLinear(prev_dim, h_dim, grid_size=grid_size, spline_order=spline_order),
            )
            layers.append(nn.LayerNorm(h_dim))
            layers.append(nn.Dropout(dropout))
            prev_dim = h_dim

        self.kan_layers = nn.Sequential(*layers)

        # Linear output head (final layer doesn't need B-splines)
        self.head = nn.Sequential(
            nn.Linear(prev_dim, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(B, L, F) -> (B, 1) probabilities."""
        B = x.shape[0]

        # Flatten: (B, L, F) -> (B, L*F)
        x = x.reshape(B, -1)

        # KAN layers
        x = self.kan_layers(x)

        # Output head
        out: torch.Tensor = self.head(x)
        return out


class KANModel(SequenceExpert):
    """KAN for crypto probability prediction (DirichletStacker expert).

    Input: (batch, lookback, features) sequence of feature vectors
    Output: P(event) as a single probability

    Designed to integrate as a DirichletStacker expert via predict_proba().
    """

    def __init__(
        self,
        input_dim: int = 97,
        lookback: int = 30,
        grid_size: int = 5,
        spline_order: int = 3,
        hidden_dims: list[int] | None = None,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self._lookback = lookback
        self.grid_size = grid_size
        self.spline_order = spline_order
        self.hidden_dims = hidden_dims or [64, 32]
        self.dropout = dropout

        self._net = _KANNetwork(
            input_dim=input_dim,
            lookback=lookback,
            grid_size=grid_size,
            spline_order=spline_order,
            hidden_dims=self.hidden_dims,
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
        """Predict probabilities from feature sequences.

        Args:
            X_seq: Array of shape (batch, lookback, features) or
                   (lookback, features) for a single sample.

        Returns:
            Array of probabilities, shape (batch,) or scalar for single sample.
        """
        _check_torch()

        if not self._fitted:
            raise RuntimeError("KANModel has not been trained. Call train() first.")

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

        weights_sha256 = atomic_torch_save(self._net.state_dict(), save_dir / "kan.pt")

        meta = {
            "input_dim": self.input_dim,
            "lookback": self._lookback,
            "grid_size": self.grid_size,
            "spline_order": self.spline_order,
            "hidden_dims": self.hidden_dims,
            "dropout": self.dropout,
            "fitted": self._fitted,
            "normalizer": self._normalizer.to_dict() if self._normalizer is not None else None,
            "weights_sha256": weights_sha256,
        }
        # config.json written LAST, after the weights are durably in place — it is the
        # commit marker: a reader that sees it also sees the weights it hashes.
        atomic_write_text(save_dir / "config.json", json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> KANModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "kan.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"kan checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and kan.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        model = cls(
            input_dim=meta["input_dim"],
            lookback=meta.get("lookback", 30),
            grid_size=meta.get("grid_size", 5),
            spline_order=meta.get("spline_order", 3),
            hidden_dims=meta.get("hidden_dims", [64, 32]),
            dropout=meta.get("dropout", 0.1),
        )
        model._net.load_state_dict(
            torch.load(load_dir / "kan.pt", weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        model._normalizer = SequenceNormalizer.from_dict(meta.get("normalizer"))
        return model

"""Simplified Mamba selective state-space model for crypto probability prediction.

Architecture: Conv1d local context -> input-dependent SSM scan -> gated output.
Based on Gu & Dao 2024 "Mamba: Linear-Time Sequence Modeling with Selective
State Spaces". This is a pure PyTorch reimplementation — NOT the ``mamba-ssm``
pip package — using a sequential scan that runs on CPU.

The selective mechanism makes the SSM parameters (B, C, dt) input-dependent,
allowing the model to selectively remember or forget information along the
sequence. This is the key difference from classical (time-invariant) SSMs
like S4/HiPPO.

Integrates as a DirichletStacker expert alongside XGBoost, Black-Scholes,
OptionsImplied, TabPFN, TFT, and PatchTST.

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
    import torch.nn.functional as F  # noqa: N812
except ImportError:
    torch = None  # type: ignore[assignment]
    nn = None  # type: ignore[assignment]
    F = None  # type: ignore[assignment]

_BaseModule = nn.Module if nn is not None else object


def _check_torch() -> None:
    if torch is None:
        raise ImportError(
            "MambaCryptoModel requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


class _MambaBlock(_BaseModule):  # type: ignore[valid-type, misc]
    """Single Mamba block: Conv1d -> SSM scan -> output gate.

    Implements the selective state-space mechanism where SSM parameters
    (B, C, dt) are projected from the input, making the dynamics
    input-dependent (selective).
    """

    def __init__(
        self,
        d_model: int,
        d_inner: int,
        d_state: int = 16,
        conv_kernel: int = 4,
        dt_rank: int | None = None,
    ) -> None:
        super().__init__()
        self.d_inner = d_inner
        self.d_state = d_state
        self.dt_rank = dt_rank or max(1, d_model // 16)

        # Input projection: d_model -> 2*d_inner (split into x and z branches)
        self.in_proj = nn.Linear(d_model, 2 * d_inner, bias=False)

        # Conv1d for local context (causal: pad left only)
        self.conv1d = nn.Conv1d(
            d_inner,
            d_inner,
            kernel_size=conv_kernel,
            groups=d_inner,
            padding=conv_kernel - 1,  # left-pad for causal
        )

        # SSM parameters (input-dependent -- this is the "selective" part)
        # Project from d_inner to dt_rank + 2*d_state
        self.x_proj = nn.Linear(
            d_inner,
            self.dt_rank + 2 * d_state,
            bias=False,
        )

        # dt projection: dt_rank -> d_inner
        self.dt_proj = nn.Linear(self.dt_rank, d_inner, bias=True)

        # A parameter: (d_inner, d_state) -- initialized as log of negative values
        # A = -exp(A_log) ensures A is always negative (stable dynamics)
        A = (
            torch.arange(
                1,
                d_state + 1,
                dtype=torch.float32,
            )
            .unsqueeze(0)
            .expand(d_inner, -1)
        )
        self.A_log = nn.Parameter(torch.log(A))

        # D parameter: skip connection (d_inner,)
        self.D = nn.Parameter(torch.ones(d_inner))

        # Output projection: d_inner -> d_model
        self.out_proj = nn.Linear(d_inner, d_model, bias=False)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(B, L, d_model) -> (B, L, d_model)."""
        _B, L, _ = x.shape

        # Input projection and split
        xz = self.in_proj(x)  # (B, L, 2*d_inner)
        x_branch, z = xz.chunk(2, dim=-1)  # each (B, L, d_inner)

        # Conv1d for local context (causal)
        x_conv = x_branch.transpose(1, 2)  # (B, d_inner, L)
        x_conv = self.conv1d(x_conv)[:, :, :L]  # Trim to causal
        x_conv = x_conv.transpose(1, 2)  # (B, L, d_inner)
        x_branch = F.silu(x_conv)  # SiLU activation

        # Compute input-dependent SSM parameters
        x_ssm = self.x_proj(x_branch)  # (B, L, dt_rank + 2*d_state)
        dt, B_param, C_param = x_ssm.split(
            [self.dt_rank, self.d_state, self.d_state],
            dim=-1,
        )
        dt = F.softplus(self.dt_proj(dt))  # (B, L, d_inner), positive

        # A is always negative (stable)
        A = -torch.exp(self.A_log)  # (d_inner, d_state)

        # Sequential SSM scan (simplified, CPU-friendly)
        y = self._ssm_scan(x_branch, dt, A, B_param, C_param)

        # Skip connection
        y = y + self.D.unsqueeze(0).unsqueeze(0) * x_branch

        # Output gate
        y = y * F.silu(z)

        # Output projection
        out: torch.Tensor = self.out_proj(y)
        return out

    def _ssm_scan(
        self,
        x: torch.Tensor,
        dt: torch.Tensor,
        A: torch.Tensor,
        B: torch.Tensor,
        C: torch.Tensor,
    ) -> torch.Tensor:
        """Simplified sequential SSM scan.

        Computes: h_t = A_bar * h_{t-1} + B_bar * x_t
                  y_t = C_t * h_t

        where A_bar = exp(dt * A), B_bar = dt * B * x

        Args:
            x: (B, L, d_inner)
            dt: (B, L, d_inner) -- positive time steps
            A: (d_inner, d_state) -- always negative
            B: (B, L, d_state)
            C: (B, L, d_state)

        Returns:
            (B, L, d_inner)
        """
        batch, seq_len, d_inner = x.shape
        d_state = A.shape[1]

        # Discretize: A_bar = exp(dt * A)
        # dt: (B,L,d_inner,1) * A: (1,1,d_inner,d_state) -> (B,L,d_inner,d_state)
        dt_A = dt.unsqueeze(-1) * A.unsqueeze(0).unsqueeze(0)
        A_bar = torch.exp(dt_A)

        # B_bar = dt * B * x (input-dependent)
        # dt: (B,L,d_inner,1), B: (B,L,1,d_state), x: (B,L,d_inner,1)
        B_bar = dt.unsqueeze(-1) * B.unsqueeze(2) * x.unsqueeze(-1)  # (B, L, d_inner, d_state)

        # Sequential scan
        h = torch.zeros(
            batch,
            d_inner,
            d_state,
            device=x.device,
            dtype=x.dtype,
        )
        ys = []

        for t in range(seq_len):
            h = A_bar[:, t] * h + B_bar[:, t]  # (B, d_inner, d_state)
            y_t = (h * C[:, t].unsqueeze(1)).sum(dim=-1)  # (B, d_inner)
            ys.append(y_t)

        return torch.stack(ys, dim=1)  # (B, L, d_inner)


class _MambaNetwork(_BaseModule):  # type: ignore[valid-type, misc]
    """Stack of Mamba blocks -> binary output."""

    def __init__(
        self,
        input_dim: int,
        d_model: int = 64,
        d_inner: int = 128,
        d_state: int = 16,
        n_layers: int = 4,
        conv_kernel: int = 4,
        dropout: float = 0.1,
    ) -> None:
        super().__init__()
        self.input_proj = nn.Linear(input_dim, d_model)

        self.layers = nn.ModuleList(
            [_MambaBlock(d_model, d_inner, d_state, conv_kernel) for _ in range(n_layers)]
        )
        self.norms = nn.ModuleList([nn.LayerNorm(d_model) for _ in range(n_layers)])
        self.dropout = nn.Dropout(dropout)

        self.output_head = nn.Sequential(
            nn.Linear(d_model, d_model // 2),
            nn.ReLU(),
            nn.Dropout(dropout),
            nn.Linear(d_model // 2, 1),
            nn.Sigmoid(),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        """(B, L, F) -> (B, 1) probabilities."""
        x = self.input_proj(x)  # (B, L, d_model)

        for layer, norm in zip(self.layers, self.norms):
            residual = x
            x = norm(x)
            x = layer(x)
            x = self.dropout(x) + residual  # Pre-norm residual

        # Mean pool over sequence
        x = x.mean(dim=1)  # (B, d_model)
        out: torch.Tensor = self.output_head(x)
        return out


class MambaCryptoModel(SequenceExpert):
    """Mamba SSM for crypto probability prediction (DirichletStacker expert).

    Input: (batch, lookback, features) sequence of feature vectors
    Output: P(event) as a single probability

    Designed to integrate as a DirichletStacker expert via predict_proba().
    """

    def __init__(
        self,
        input_dim: int = 97,
        lookback: int = 30,
        d_model: int = 64,
        d_inner: int = 128,
        d_state: int = 16,
        n_layers: int = 4,
        conv_kernel: int = 4,
        dropout: float = 0.1,
    ) -> None:
        _check_torch()
        self.input_dim = input_dim
        self._lookback = lookback
        self.d_model = d_model
        self.d_inner = d_inner
        self.d_state = d_state
        self.n_layers = n_layers
        self.conv_kernel = conv_kernel
        self.dropout = dropout

        self._net = _MambaNetwork(
            input_dim=input_dim,
            d_model=d_model,
            d_inner=d_inner,
            d_state=d_state,
            n_layers=n_layers,
            conv_kernel=conv_kernel,
            dropout=dropout,
        )
        self._fitted = False
        # Per-feature z-score stats; fit by the trainer, applied in
        # predict_proba, persisted in save/load. None = identity (legacy
        # models trained before normalization landed still load + run).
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
            raise RuntimeError("MambaCryptoModel has not been trained. Call train() first.")

        single = X_seq.ndim == 2
        if single:
            X_seq = X_seq[np.newaxis, ...]  # (1, L, F)

        # Standardize BEFORE nan_to_num so missing values map to the feature
        # mean (0 after centering), not a raw 0 that may be far from typical.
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

        weights_sha256 = atomic_torch_save(self._net.state_dict(), save_dir / "mamba_model.pt")

        meta = {
            "input_dim": self.input_dim,
            "lookback": self._lookback,
            "d_model": self.d_model,
            "d_inner": self.d_inner,
            "d_state": self.d_state,
            "n_layers": self.n_layers,
            "conv_kernel": self.conv_kernel,
            "dropout": self.dropout,
            "fitted": self._fitted,
            "normalizer": self._normalizer.to_dict() if self._normalizer is not None else None,
            "weights_sha256": weights_sha256,
        }
        # config.json written LAST, after the weights are durably in place — it is the
        # commit marker: a reader that sees it also sees the weights it hashes.
        atomic_write_text(save_dir / "config.json", json.dumps(meta, indent=2))

    @classmethod
    def load(cls, path: str) -> MambaCryptoModel:
        """Load model from directory."""
        _check_torch()
        load_dir = Path(path)
        meta = json.loads((load_dir / "config.json").read_text())
        weights_path = load_dir / "mamba_model.pt"
        expected_sha256 = meta.get("weights_sha256")
        if expected_sha256 is not None:
            actual_sha256 = hashlib.sha256(weights_path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256:
                raise CheckpointIntegrityError(
                    f"mamba checkpoint at {load_dir}: weights_sha256 mismatch "
                    f"(config expects {expected_sha256}, weights file hashes to "
                    f"{actual_sha256}) — config.json and mamba_model.pt come from "
                    "different save() calls (mixed-write window)"
                )
        # else: legacy artifact saved before weights_sha256 existed — load as before.

        model = cls(
            input_dim=meta["input_dim"],
            lookback=meta.get("lookback", 30),
            d_model=meta.get("d_model", 64),
            d_inner=meta.get("d_inner", 128),
            d_state=meta.get("d_state", 16),
            n_layers=meta.get("n_layers", 4),
            conv_kernel=meta.get("conv_kernel", 4),
            dropout=meta.get("dropout", 0.1),
        )
        model._net.load_state_dict(
            torch.load(load_dir / "mamba_model.pt", weights_only=True, map_location="cpu"),
        )
        model._fitted = meta.get("fitted", True)
        model._normalizer = SequenceNormalizer.from_dict(meta.get("normalizer"))
        return model

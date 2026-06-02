"""Abstract base class for deep learning sequence prediction experts.

All 10 DL models (TFT, PatchTST, Mamba, iTransformer, KAN, WaveNet,
Diffusion, TransformerXL, FinCast, GNN) implement this interface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

import numpy as np


class SequenceNormalizer:
    """Per-feature standardization for DL sequence experts (z-score).

    WHY THIS EXISTS — the crypto DL experts were fed RAW, unnormalized
    features (prices ~5e4, volumes ~1e9, returns ~1e-2 all mixed). None of
    the 5 crypto trainers standardized. XGBoost/trees don't care (splits are
    scale-invariant), but the sequence nets do — and the *recurrent* ones
    catastrophically: Mamba's SSM scan accumulates ``B_bar = dt·B·x`` over the
    lookback, so large-magnitude inputs saturate the pre-sigmoid logit and the
    output pins at 0 (verified 2026-06-02: crypto_mamba_v17 emitted ~0.0 with
    only 8 distinct values over 89k live decisions). Attention nets (TFT)
    degrade more gently to base-rate ~0.5. Standardizing inputs is the
    textbook fix.

    Fit on the TRAIN tensor only; the stats are persisted with the model and
    applied identically at inference, so there is NO train/serve skew (the
    same failure mode that bit the equities gkx/sr path). NaN-safe: stats are
    computed over finite values and a constant/zero-variance feature gets
    std=1 (→ passes through as 0 after the model's own nan_to_num).
    """

    def __init__(self, mean: np.ndarray, std: np.ndarray) -> None:
        self.mean = np.asarray(mean, dtype=np.float32)
        self.std = np.asarray(std, dtype=np.float32)

    @classmethod
    def fit(cls, x: np.ndarray, *, eps: float = 1e-6) -> SequenceNormalizer:
        """Fit per-feature mean/std over a (..., n_features) array.

        Reduces over every axis except the last (so a (N, L, F) sequence
        tensor yields F means/stds). Uses nan-aware reductions; a feature
        with zero or non-finite variance gets std=1 so transform is a no-op
        shift that the downstream nan_to_num zeroes out.
        """
        arr = np.asarray(x, dtype=np.float64)
        axes = tuple(range(arr.ndim - 1))
        with np.errstate(invalid="ignore"):
            mean = np.nanmean(arr, axis=axes)
            std = np.nanstd(arr, axis=axes)
        mean = np.nan_to_num(mean, nan=0.0)
        std = np.nan_to_num(std, nan=0.0)
        std = np.where(std < eps, 1.0, std)
        return cls(mean.astype(np.float32), std.astype(np.float32))

    def transform(self, x: np.ndarray) -> np.ndarray:
        """Apply ``(x - mean) / std`` broadcasting over the feature axis."""
        return (np.asarray(x, dtype=np.float32) - self.mean) / self.std

    def to_dict(self) -> dict[str, Any]:
        return {"mean": self.mean.tolist(), "std": self.std.tolist()}

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> SequenceNormalizer | None:
        if not d or "mean" not in d or "std" not in d:
            return None
        return cls(np.asarray(d["mean"], dtype=np.float32), np.asarray(d["std"], dtype=np.float32))


class SequenceExpert(ABC):
    """Interface for DL sequence models used as ensemble experts."""

    @abstractmethod
    def predict_single(self, features: np.ndarray) -> float:
        """Predict probability from feature sequence.

        Args:
            features: Array of shape (lookback, n_features).
        Returns:
            Probability estimate (0.0-1.0).
        """

    @property
    @abstractmethod
    def is_fitted(self) -> bool:
        """Whether the model has been trained/loaded."""

    @classmethod
    @abstractmethod
    def load(cls, path: str) -> SequenceExpert:
        """Load model from directory."""

    @property
    @abstractmethod
    def lookback(self) -> int:
        """Number of time steps required in the input sequence."""

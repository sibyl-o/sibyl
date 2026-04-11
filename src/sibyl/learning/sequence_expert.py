"""Abstract base class for deep learning sequence prediction experts.

All 10 DL models (TFT, PatchTST, Mamba, iTransformer, KAN, WaveNet,
Diffusion, TransformerXL, FinCast, GNN) implement this interface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod

import numpy as np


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

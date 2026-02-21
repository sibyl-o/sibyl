"""PCA-based feature drift detector.

Detects when feature distributions shift by monitoring reconstruction error
from a PCA model fitted on training data.  High reconstruction error
indicates out-of-distribution features.

Uses ``numpy.linalg.svd`` directly — no sklearn dependency.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeatureDriftResult:
    """Result of a drift check."""

    is_drifting: bool
    reconstruction_error: float
    threshold: float
    n_features: int
    n_components: int


class PCADriftDetector:
    """Fit PCA on training features.  At inference, high reconstruction error
    = out-of-distribution features.
    """

    def __init__(
        self,
        n_components: float | int = 0.95,
        threshold_k: float = 3.0,
    ) -> None:
        self._n_components_param = n_components
        self._threshold_k = threshold_k

        # Fitted state
        self._mean: np.ndarray | None = None
        self._components: np.ndarray | None = None  # (n_components, n_features)
        self._n_features: int = 0
        self._n_components: int = 0
        self._threshold: float = 0.0
        self._fitted = False

    def fit(self, features: np.ndarray) -> None:
        """Fit PCA on training features and compute reconstruction error threshold.

        Args:
            features: 2D array of shape (n_samples, n_features).
        """
        if features.ndim != 2:
            raise ValueError("features must be a 2D array")
        n_samples, n_features = features.shape
        if n_samples < 2:
            raise ValueError("need at least 2 samples to fit")

        self._n_features = n_features

        # Center the data
        self._mean = features.mean(axis=0)
        centered = features - self._mean

        # SVD
        _, s, vt = np.linalg.svd(centered, full_matrices=False)

        # Determine number of components
        if isinstance(self._n_components_param, float):
            # Variance ratio threshold
            explained_var = s**2
            total_var = explained_var.sum()
            if total_var == 0:
                self._n_components = 1
            else:
                cumulative_ratio = np.cumsum(explained_var) / total_var
                self._n_components = int(
                    np.searchsorted(cumulative_ratio, self._n_components_param) + 1
                )
                self._n_components = min(
                    self._n_components, min(n_samples, n_features)
                )
        else:
            self._n_components = min(
                int(self._n_components_param), min(n_samples, n_features)
            )

        self._components = vt[: self._n_components]

        # Compute reconstruction errors on training data for threshold
        errors = self._compute_errors(centered)
        mean_err = float(errors.mean())
        std_err = float(errors.std())
        self._threshold = mean_err + self._threshold_k * std_err
        self._fitted = True

    def check(self, features: np.ndarray) -> FeatureDriftResult:
        """Check if features show drift (high reconstruction error)."""
        if not self._fitted:
            raise RuntimeError("must call fit() before check()")

        error = self.reconstruction_error(features)
        return FeatureDriftResult(
            is_drifting=error > self._threshold,
            reconstruction_error=error,
            threshold=self._threshold,
            n_features=self._n_features,
            n_components=self._n_components,
        )

    def reconstruction_error(self, features: np.ndarray) -> float:
        """Mean reconstruction error for the given features."""
        if not self._fitted:
            raise RuntimeError("must call fit() before reconstruction_error()")

        if features.ndim == 1:
            features = features.reshape(1, -1)
        centered = features - self._mean
        errors = self._compute_errors(centered)
        return float(errors.mean())

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._mean is not None and self._components is not None
        data = {
            "n_components_param": self._n_components_param,
            "threshold_k": self._threshold_k,
            "mean": self._mean.tolist(),
            "components": self._components.tolist(),
            "n_features": self._n_features,
            "n_components": self._n_components,
            "threshold": self._threshold,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> PCADriftDetector:
        data = json.loads(path.read_text())
        detector = cls(
            n_components=data["n_components_param"],
            threshold_k=data["threshold_k"],
        )
        detector._mean = np.array(data["mean"])
        detector._components = np.array(data["components"])
        detector._n_features = data["n_features"]
        detector._n_components = data["n_components"]
        detector._threshold = data["threshold"]
        detector._fitted = True
        return detector

    # -- Internal ---------------------------------------------------------

    def _compute_errors(self, centered: np.ndarray) -> np.ndarray:
        """Per-sample reconstruction error (squared L2 norm of residual)."""
        assert self._components is not None
        projected = centered @ self._components.T  # (n, k)
        reconstructed = projected @ self._components  # (n, d)
        residual = centered - reconstructed
        result: np.ndarray = np.sum(residual**2, axis=1)
        return result

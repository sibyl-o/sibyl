"""Autoencoder-based OOD (out-of-distribution) drift detector.

Non-linear complement to PCADriftDetector.  Captures distributional
patterns that linear PCA misses (e.g., bimodal→unimodal shifts,
non-linear correlation changes).

Architecture: d → d//2 → d//4 → d//2 → d  (symmetric, ReLU activations).
Training: mini-batch SGD with momentum.  Pure numpy — no PyTorch.

Mirrors the PCADriftDetector interface exactly:
    detector.fit(X_train)
    result = detector.check(X_test)
    error = detector.reconstruction_error(X_test)

Usage:
    from sibyl.learning.autoencoder_drift import AutoencoderDriftDetector

    detector = AutoencoderDriftDetector(threshold_k=3.0)
    detector.fit(training_features)
    result = detector.check(new_features)
    if result.is_drifting:
        logger.warning("Non-linear drift detected: %.4f", result.reconstruction_error)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AutoencoderDriftResult:
    """Result of an autoencoder drift check."""

    is_drifting: bool
    reconstruction_error: float
    threshold: float
    n_features: int
    latent_dim: int


class AutoencoderDriftDetector:
    """Shallow autoencoder for non-linear OOD detection.

    Architecture: input(d) → hidden(d//2) → latent(d//4) → hidden(d//2) → output(d)
    Activation: ReLU (hidden layers), linear (output).
    Training: mini-batch SGD with momentum on MSE loss.

    Args:
        latent_dim: Bottleneck dimension (default: input_dim // 4).
        hidden_dim: Hidden layer dimension (default: input_dim // 2).
        threshold_k: Z-score multiplier for drift threshold.
        n_epochs: Training epochs.
        batch_size: Mini-batch size.
        lr: Learning rate.
        momentum: SGD momentum.
        seed: Random seed for reproducibility.
    """

    def __init__(
        self,
        latent_dim: int | None = None,
        hidden_dim: int | None = None,
        threshold_k: float = 3.0,
        n_epochs: int = 100,
        batch_size: int = 64,
        lr: float = 0.001,
        momentum: float = 0.9,
        seed: int = 42,
    ) -> None:
        self._latent_dim_param = latent_dim
        self._hidden_dim_param = hidden_dim
        self._threshold_k = threshold_k
        self._n_epochs = n_epochs
        self._batch_size = batch_size
        self._lr = lr
        self._momentum = momentum
        self._seed = seed

        # Fitted state
        self._weights: list[np.ndarray] = []
        self._biases: list[np.ndarray] = []
        self._mean: np.ndarray | None = None
        self._std: np.ndarray | None = None
        self._n_features: int = 0
        self._latent_dim: int = 0
        self._hidden_dim: int = 0
        self._threshold: float = 0.0
        self._fitted = False

    @property
    def fitted(self) -> bool:
        return self._fitted

    def fit(self, features: np.ndarray) -> None:
        """Fit autoencoder on training features and compute error threshold.

        Args:
            features: 2D array of shape (n_samples, n_features).
        """
        if features.ndim != 2:
            raise ValueError("features must be a 2D array")
        n_samples, n_features = features.shape
        if n_samples < 2:
            raise ValueError("need at least 2 samples to fit")

        self._n_features = n_features

        # Determine architecture dimensions
        self._hidden_dim = self._hidden_dim_param or max(2, n_features // 2)
        self._latent_dim = self._latent_dim_param or max(1, n_features // 4)

        # Z-score normalization
        self._mean = features.mean(axis=0)
        self._std = features.std(axis=0)
        # Prevent division by zero
        self._std[self._std < 1e-8] = 1.0
        X_norm = (features - self._mean) / self._std

        # Initialize weights (He initialization for ReLU)
        rng = np.random.RandomState(self._seed)
        layer_dims = [
            n_features,
            self._hidden_dim,
            self._latent_dim,
            self._hidden_dim,
            n_features,
        ]

        self._weights = []
        self._biases = []
        for i in range(len(layer_dims) - 1):
            fan_in = layer_dims[i]
            fan_out = layer_dims[i + 1]
            scale = np.sqrt(2.0 / fan_in)
            self._weights.append(rng.randn(fan_in, fan_out).astype(np.float64) * scale)
            self._biases.append(np.zeros(fan_out, dtype=np.float64))

        # Train with mini-batch SGD + momentum
        velocity_w = [np.zeros_like(w) for w in self._weights]
        velocity_b = [np.zeros_like(b) for b in self._biases]

        n_batches = max(1, n_samples // self._batch_size)

        for epoch in range(self._n_epochs):
            # Shuffle
            perm = rng.permutation(n_samples)
            X_shuffled = X_norm[perm]

            epoch_loss = 0.0
            for batch_start in range(0, n_samples, self._batch_size):
                batch = X_shuffled[batch_start : batch_start + self._batch_size]
                loss, grads_w, grads_b = self._forward_backward(batch)
                epoch_loss += loss

                # SGD + momentum update
                for j in range(len(self._weights)):
                    velocity_w[j] = self._momentum * velocity_w[j] - self._lr * grads_w[j]
                    velocity_b[j] = self._momentum * velocity_b[j] - self._lr * grads_b[j]
                    self._weights[j] += velocity_w[j]
                    self._biases[j] += velocity_b[j]

            if (epoch + 1) % 50 == 0:
                logger.debug(
                    "AE epoch %d/%d: loss=%.6f",
                    epoch + 1,
                    self._n_epochs,
                    epoch_loss / n_batches,
                )

        # Compute reconstruction errors on training data for threshold
        errors = self._compute_per_sample_errors(X_norm)
        mean_err = float(errors.mean())
        std_err = float(errors.std())
        self._threshold = mean_err + self._threshold_k * std_err
        self._fitted = True

        logger.info(
            "AutoencoderDrift fitted: %d features → %d latent, "
            "threshold=%.6f (mean=%.6f + %.1f*std=%.6f)",
            n_features,
            self._latent_dim,
            self._threshold,
            mean_err,
            self._threshold_k,
            std_err,
        )

    def check(self, features: np.ndarray) -> AutoencoderDriftResult:
        """Check if features show drift (high reconstruction error)."""
        if not self._fitted:
            raise RuntimeError("must call fit() before check()")

        error = self.reconstruction_error(features)
        return AutoencoderDriftResult(
            is_drifting=error > self._threshold,
            reconstruction_error=error,
            threshold=self._threshold,
            n_features=self._n_features,
            latent_dim=self._latent_dim,
        )

    def reconstruction_error(self, features: np.ndarray) -> float:
        """Mean reconstruction error for the given features."""
        if not self._fitted:
            raise RuntimeError("must call fit() before reconstruction_error()")

        if features.ndim == 1:
            features = features.reshape(1, -1)

        assert self._mean is not None and self._std is not None
        X_norm = (features - self._mean) / self._std
        errors = self._compute_per_sample_errors(X_norm)
        return float(errors.mean())

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._mean is not None and self._std is not None
        data = {
            "latent_dim_param": self._latent_dim_param,
            "hidden_dim_param": self._hidden_dim_param,
            "threshold_k": self._threshold_k,
            "n_epochs": self._n_epochs,
            "batch_size": self._batch_size,
            "lr": self._lr,
            "momentum": self._momentum,
            "seed": self._seed,
            "mean": self._mean.tolist(),
            "std": self._std.tolist(),
            "n_features": self._n_features,
            "latent_dim": self._latent_dim,
            "hidden_dim": self._hidden_dim,
            "threshold": self._threshold,
            "weights": [w.tolist() for w in self._weights],
            "biases": [b.tolist() for b in self._biases],
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> AutoencoderDriftDetector:
        data = json.loads(path.read_text())
        detector = cls(
            latent_dim=data.get("latent_dim_param"),
            hidden_dim=data.get("hidden_dim_param"),
            threshold_k=data["threshold_k"],
            n_epochs=data["n_epochs"],
            batch_size=data["batch_size"],
            lr=data["lr"],
            momentum=data.get("momentum", 0.9),
            seed=data["seed"],
        )
        detector._mean = np.array(data["mean"])
        detector._std = np.array(data["std"])
        detector._n_features = data["n_features"]
        detector._latent_dim = data["latent_dim"]
        detector._hidden_dim = data["hidden_dim"]
        detector._threshold = data["threshold"]
        detector._weights = [np.array(w) for w in data["weights"]]
        detector._biases = [np.array(b) for b in data["biases"]]
        detector._fitted = True
        return detector

    # -- Internal ---------------------------------------------------------

    def _forward(
        self, X: np.ndarray,
    ) -> tuple[np.ndarray, list[np.ndarray], list[np.ndarray]]:
        """Forward pass through the autoencoder.

        Returns (output, activations, pre_activations) where:
          - activations[i] = input to layer i (post-ReLU of layer i-1, or X for i=0)
          - pre_activations[i] = linear output of layer i before activation
        """
        activations: list[np.ndarray] = [X]
        pre_activations: list[np.ndarray] = []
        h = X

        n_layers = len(self._weights)
        for i in range(n_layers):
            z = h @ self._weights[i] + self._biases[i]
            pre_activations.append(z)
            if i < n_layers - 1:
                # ReLU for hidden layers
                h = np.maximum(0, z)
            else:
                # Linear for output layer
                h = z
            activations.append(h)

        return h, activations, pre_activations

    def _forward_backward(
        self,
        X: np.ndarray,
    ) -> tuple[float, list[np.ndarray], list[np.ndarray]]:
        """Forward + backward pass.  Returns (loss, grad_weights, grad_biases)."""
        batch_size = X.shape[0]
        output, activations, pre_activations = self._forward(X)

        # MSE loss
        residual = output - X
        loss = float(np.mean(residual**2))

        # Backprop
        n_layers = len(self._weights)
        grads_w: list[np.ndarray] = [np.zeros_like(w) for w in self._weights]
        grads_b: list[np.ndarray] = [np.zeros_like(b) for b in self._biases]

        # Output layer gradient (linear activation)
        delta = (2.0 / batch_size) * residual

        for i in range(n_layers - 1, -1, -1):
            grads_w[i] = activations[i].T @ delta / batch_size
            grads_b[i] = delta.mean(axis=0)

            if i > 0:
                delta = delta @ self._weights[i].T
                # ReLU derivative: use pre-activation of layer i-1
                delta = delta * (pre_activations[i - 1] > 0).astype(np.float64)

        return loss, grads_w, grads_b

    def _compute_per_sample_errors(self, X_norm: np.ndarray) -> np.ndarray:
        """Per-sample reconstruction error (MSE)."""
        output, _, _ = self._forward(X_norm)
        residual = X_norm - output
        result: np.ndarray = np.mean(residual**2, axis=1)
        return result

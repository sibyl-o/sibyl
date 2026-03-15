"""MLP-based ensemble stacker for expert probability combination.

Learns context-dependent expert weighting via a small neural network.
Unlike DirichletStacker (static Bayesian weights), the NeuralStacker
captures interactions between correlated experts and adapts weights
based on market context (regime, volatility, TTE).

Architecture:
    Input: [expert_1_prob, ..., expert_n_prob, context_features]
      -> Linear(n_in, 32) -> ReLU -> Dropout(0.2)
      -> Linear(32, 16) -> ReLU -> Dropout(0.2)
      -> Linear(16, 1) -> Sigmoid
    Output: calibrated probability

References:
    - Wolpert, D. (1992). "Stacked Generalization." Neural Networks 5(2).
    - Breiman, L. (1996). "Stacked Regressions." Machine Learning 24(1).

Usage::

    from sibyl.learning.neural_stacker import NeuralStacker

    stacker = NeuralStacker(expert_names=["ml", "bs", "tft"])
    stacker.fit(expert_predictions, labels)
    prob = stacker.combine({"ml": 0.7, "bs": 0.6, "tft": 0.65})
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)


class NeuralStacker:
    """MLP stacker for combining expert predictions with optional context.

    Parameters:
        expert_names: Ordered list of expert names.
        context_dim: Number of context features (0 = no context).
        hidden_sizes: Hidden layer sizes. Default (32, 16).
        dropout: Dropout rate during training. Default 0.2.
        learning_rate: Adam learning rate. Default 1e-3.
        patience: Early stopping patience (epochs). Default 10.
        max_epochs: Maximum training epochs. Default 200.
    """

    def __init__(
        self,
        expert_names: list[str],
        context_dim: int = 0,
        hidden_sizes: tuple[int, ...] = (32, 16),
        dropout: float = 0.2,
        learning_rate: float = 0.1,
        patience: int = 20,
        max_epochs: int = 500,
    ) -> None:
        self._expert_names = list(expert_names)
        self._context_dim = context_dim
        self._hidden_sizes = hidden_sizes
        self._dropout = dropout
        self._lr = learning_rate
        self._patience = patience
        self._max_epochs = max_epochs
        self._fitted = False

        self._input_dim = len(expert_names) + context_dim
        # Weights stored as list of (weight_matrix, bias_vector) tuples
        self._layers: list[tuple[np.ndarray, np.ndarray]] = []
        self._build_layers()

    def _build_layers(self) -> None:
        """Initialize layer weights with Xavier initialization."""
        rng = np.random.default_rng(42)
        dims = [self._input_dim, *self._hidden_sizes, 1]
        self._layers = []
        for i in range(len(dims) - 1):
            fan_in, fan_out = dims[i], dims[i + 1]
            scale = np.sqrt(2.0 / (fan_in + fan_out))
            w = rng.normal(0, scale, (fan_in, fan_out))
            b = np.zeros(fan_out)
            self._layers.append((w, b))

    @staticmethod
    def _relu(x: np.ndarray) -> np.ndarray:
        return np.maximum(0, x)  # type: ignore[no-any-return]

    @staticmethod
    def _sigmoid(x: np.ndarray) -> np.ndarray:
        # Numerically stable sigmoid
        return np.where(  # type: ignore[no-any-return]
            x >= 0,
            1.0 / (1.0 + np.exp(-x)),
            np.exp(x) / (1.0 + np.exp(x)),
        )

    def _forward(
        self,
        x: np.ndarray,
        training: bool = False,
        rng: np.random.Generator | None = None,
    ) -> np.ndarray:
        """Forward pass through MLP.

        Args:
            x: Input array of shape (batch, input_dim).
            training: If True, apply dropout.
            rng: RNG for dropout masks.

        Returns:
            Output probabilities of shape (batch, 1).
        """
        h = x
        for i, (w, b) in enumerate(self._layers):
            h = h @ w + b
            if i < len(self._layers) - 1:
                # Hidden layer: ReLU + dropout
                h = self._relu(h)
                if training and self._dropout > 0 and rng is not None:
                    mask = (rng.random(h.shape) > self._dropout).astype(np.float64)
                    h = h * mask / (1.0 - self._dropout)
            else:
                # Output layer: sigmoid
                h = self._sigmoid(h)
        return h

    def fit(
        self,
        expert_predictions: dict[str, np.ndarray],
        labels: np.ndarray,
        context: np.ndarray | None = None,
    ) -> None:
        """Train the MLP stacker on validation data.

        Args:
            expert_predictions: {expert_name: array of probabilities}.
            labels: Binary labels (0/1) array.
            context: Optional context features, shape (n_samples, context_dim).
        """
        n = len(labels)
        if n == 0:
            return

        # Build input matrix
        x_parts = []
        for name in self._expert_names:
            if name in expert_predictions:
                x_parts.append(np.asarray(expert_predictions[name]).reshape(-1, 1))
            else:
                x_parts.append(np.full((n, 1), 0.5))

        if context is not None:
            ctx = np.asarray(context)
            if ctx.ndim == 1:
                ctx = ctx.reshape(-1, 1)
            x_parts.append(ctx)

        x = np.hstack(x_parts).astype(np.float64)
        y = np.asarray(labels, dtype=np.float64).reshape(-1, 1)

        # Reinitialize weights
        self._build_layers()

        best_loss = float("inf")
        best_layers = [(w.copy(), b.copy()) for w, b in self._layers]
        epochs_no_improve = 0

        for epoch in range(self._max_epochs):
            # Forward pass — cache pre-activations (z) and post-activations (a)
            zs: list[np.ndarray] = []  # pre-activation at each layer
            a_s: list[np.ndarray] = [x]  # post-activation; a_s[0] = input
            h = x
            for i, (w, b) in enumerate(self._layers):
                z = h @ w + b
                zs.append(z)
                if i < len(self._layers) - 1:
                    h = self._relu(z)
                else:
                    h = self._sigmoid(z)
                a_s.append(h)

            p = a_s[-1]  # output probabilities

            # BCE loss
            eps = 1e-7
            p_clip = np.clip(p, eps, 1 - eps)
            loss = -np.mean(y * np.log(p_clip) + (1 - y) * np.log(1 - p_clip))

            if loss < best_loss - 1e-6:
                best_loss = loss
                best_layers = [(w.copy(), b.copy()) for w, b in self._layers]
                epochs_no_improve = 0
            else:
                epochs_no_improve += 1

            if epochs_no_improve >= self._patience:
                logger.debug("NeuralStacker early stop at epoch %d, loss=%.4f", epoch, best_loss)
                break

            # Backward pass — accumulate all gradients first, then apply
            # dL/dz for output layer (BCE + sigmoid): p - y
            delta = p_clip - y  # (batch, 1)

            grads: list[tuple[np.ndarray, np.ndarray]] = [
                (np.empty(0), np.empty(0))
            ] * len(self._layers)

            for i in range(len(self._layers) - 1, -1, -1):
                # Gradient for weights and bias at layer i
                dw = a_s[i].T @ delta / n
                db = np.mean(delta, axis=0)
                grads[i] = (dw, db)

                if i > 0:
                    # Propagate through layer using current (un-updated) weights
                    delta = delta @ self._layers[i][0].T
                    # ReLU gradient for previous activation
                    delta = delta * (zs[i - 1] > 0).astype(np.float64)

            # Apply all weight updates at once (prevents gradient corruption)
            for i in range(len(self._layers)):
                w, b = self._layers[i]
                dw, db = grads[i]
                self._layers[i] = (w - self._lr * dw, b - self._lr * db)

        self._layers = best_layers
        self._fitted = True
        logger.info(
            "NeuralStacker fitted: %d experts, %d samples, loss=%.4f",
            len(self._expert_names),
            n,
            best_loss,
        )

    def consensus_filter(
        self,
        expert_probs: dict[str, float],
        min_agreement: float = 0.6,
    ) -> tuple[dict[str, float], float, bool]:
        """Pre-filter expert predictions by directional agreement.

        Same interface as DirichletStacker.consensus_filter — requires a
        minimum fraction of experts to agree on direction (p > 0.5 vs p < 0.5).

        Returns (filtered_probs, agreement_ratio, rejected).
        """
        if min_agreement <= 0.0:
            return expert_probs, 1.0, False

        contributing = {
            name: p for name, p in expert_probs.items() if name in self._expert_names
        }
        if len(contributing) <= 1:
            return expert_probs, 1.0, False

        n_yes = sum(1 for p in contributing.values() if p > 0.5)
        n_no = len(contributing) - n_yes
        majority = max(n_yes, n_no)
        agreement_ratio = majority / len(contributing)

        rejected = agreement_ratio < min_agreement
        if rejected:
            logger.debug(
                "Neural consensus rejected: %d/%d agree (%.1f%% < %.1f%%)",
                majority,
                len(contributing),
                agreement_ratio * 100,
                min_agreement * 100,
            )
            return {}, agreement_ratio, True

        return expert_probs, agreement_ratio, False

    def combine(
        self,
        expert_probs: dict[str, float],
        context: dict[str, float] | None = None,
    ) -> float:
        """Combine expert predictions into a single probability.

        Args:
            expert_probs: {expert_name: probability}.
            context: Optional context features as dict.

        Returns:
            Combined probability in [0, 1].
        """
        if not self._fitted:
            # Fallback to simple average
            vals = [expert_probs.get(n, 0.5) for n in self._expert_names]
            return float(np.mean(vals))

        parts = [expert_probs.get(n, 0.5) for n in self._expert_names]
        if context is not None and self._context_dim > 0:
            parts.extend(context.get(f"ctx_{i}", 0.0) for i in range(self._context_dim))

        x = np.array(parts, dtype=np.float64).reshape(1, -1)
        p = self._forward(x, training=False)
        return float(p[0, 0])

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def expert_names(self) -> list[str]:
        return list(self._expert_names)

    def save(self, path: Path) -> None:
        """Save model to JSON + NPZ format.

        Saves config as JSON and weights as compressed numpy arrays.
        """
        if not self._fitted:
            raise RuntimeError("Cannot save unfitted NeuralStacker")

        path = Path(path)
        config = {
            "expert_names": self._expert_names,
            "context_dim": self._context_dim,
            "hidden_sizes": list(self._hidden_sizes),
            "dropout": self._dropout,
            "n_layers": len(self._layers),
        }
        path.write_text(json.dumps(config, indent=2))

        # Save weights alongside config
        weight_path = path.with_suffix(".npz")
        arrays: dict[str, np.ndarray] = {}
        for i, (w, b) in enumerate(self._layers):
            arrays[f"w_{i}"] = w
            arrays[f"b_{i}"] = b
        np.savez_compressed(weight_path, **arrays)  # type: ignore[arg-type]

        logger.info("NeuralStacker saved to %s", path)

    @classmethod
    def load(cls, path: Path) -> NeuralStacker:
        """Load model from JSON + NPZ format."""
        path = Path(path)
        config = json.loads(path.read_text())

        stacker = cls(
            expert_names=config["expert_names"],
            context_dim=config.get("context_dim", 0),
            hidden_sizes=tuple(config.get("hidden_sizes", [32, 16])),
            dropout=config.get("dropout", 0.2),
        )

        weight_path = path.with_suffix(".npz")
        data = np.load(weight_path)
        layers = []
        for i in range(config["n_layers"]):
            w = data[f"w_{i}"]
            b = data[f"b_{i}"]
            layers.append((w, b))
        stacker._layers = layers
        stacker._fitted = True

        return stacker

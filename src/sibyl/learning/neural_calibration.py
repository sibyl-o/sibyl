"""Neural calibration: Temperature Scaling (Guo 2017) + Focal Loss (Lin 2017).

Temperature Scaling fits a single scalar T on a validation set such that
``calibrated = sigmoid(logit(p) / T)``.  T > 1 softens overconfident
predictions, T < 1 sharpens underconfident ones, T = 1 is identity.

Focal Loss down-weights easy examples via ``FL(p_t) = -alpha_t (1-p_t)^gamma log(p_t)``.
gamma=0 reduces to standard BCE; gamma=2 is the common choice from Lin et al.

``fit()`` and ``FocalLoss.__call__()`` require PyTorch (optional dep).
``transform()`` and ``compute_numpy()`` are pure math for inference.

Requires: ``torch>=2.0`` (optional dep, ``pip install 'sibyl[deep]'``).
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

try:
    import torch
except ImportError:
    torch = None  # type: ignore[assignment]

_EPS = 1e-7  # clamp for logit safety


def _check_torch() -> None:
    """Raise ImportError if torch is not available."""
    if torch is None:
        raise ImportError(
            "Neural calibration fit() requires PyTorch. Install with: pip install 'sibyl[deep]'"
        )


def _logit(p: float) -> float:
    """Logit (log-odds) with clamping for numerical safety."""
    p = max(_EPS, min(1.0 - _EPS, p))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    """Numerically stable sigmoid."""
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    exp_x = math.exp(x)
    return exp_x / (1.0 + exp_x)


class TemperatureScaler:
    """Post-hoc temperature scaling calibrator (Guo et al. 2017).

    Fits a single temperature parameter T by minimizing NLL on a
    validation set.  At inference, applies ``sigmoid(logit(p) / T)``.

    Example::

        scaler = TemperatureScaler()
        scaler.fit(val_probs, val_labels)
        calibrated = scaler.transform(0.95)  # softened if T > 1
    """

    T_MIN = 0.01
    T_MAX = 20.0

    def __init__(self, initial_temperature: float = 1.0) -> None:
        self.temperature: float = max(
            self.T_MIN,
            min(self.T_MAX, initial_temperature),
        )

    def fit(
        self,
        probs: list[float] | np.ndarray,
        labels: list[int] | np.ndarray,
        *,
        lr: float = 0.01,
        max_iter: int = 100,
    ) -> None:
        """Fit temperature by minimizing NLL via gradient descent.

        Args:
            probs:  Model output probabilities (0-1).
            labels: Binary ground-truth labels (0 or 1).
            lr:     Learning rate for gradient descent.
            max_iter: Maximum number of optimization steps.

        Raises:
            ImportError: If torch is not installed.
            ValueError: If inputs are empty or mismatched.
        """
        _check_torch()

        probs_arr = np.asarray(probs, dtype=np.float64)
        labels_arr = np.asarray(labels, dtype=np.float64)

        if probs_arr.size == 0:
            raise ValueError("probs must not be empty")
        if probs_arr.shape != labels_arr.shape:
            raise ValueError("probs and labels must have the same shape")

        # Clamp and convert to logits
        probs_clamped = np.clip(probs_arr, _EPS, 1.0 - _EPS)
        logits = np.log(probs_clamped / (1.0 - probs_clamped))

        logits_t = torch.tensor(logits, dtype=torch.float64)
        labels_t = torch.tensor(labels_arr, dtype=torch.float64)

        # Temperature as a learnable parameter (in log-space for positivity)
        log_T = torch.tensor(
            math.log(self.temperature),
            dtype=torch.float64,
            requires_grad=True,
        )

        optimizer = torch.optim.LBFGS([log_T], lr=lr, max_iter=max_iter)

        def closure() -> torch.Tensor:
            optimizer.zero_grad()
            T = torch.exp(log_T)
            scaled_logits = logits_t / T
            loss = torch.nn.functional.binary_cross_entropy_with_logits(
                scaled_logits,
                labels_t,
            )
            loss.backward()
            return loss

        optimizer.step(closure)

        # Extract and clamp T
        with torch.no_grad():
            fitted_T = float(torch.exp(log_T).item())

        self.temperature = max(self.T_MIN, min(self.T_MAX, fitted_T))
        logger.info("Temperature scaling fitted: T=%.4f", self.temperature)

    def transform(self, prob: float) -> float:
        """Apply temperature scaling to a single probability.

        Pure math -- no torch dependency.

        Args:
            prob: Raw model probability in [0, 1].

        Returns:
            Calibrated probability.
        """
        logit_p = _logit(prob)
        scaled = logit_p / self.temperature
        return _sigmoid(scaled)

    def transform_batch(self, probs: np.ndarray) -> np.ndarray:
        """Apply temperature scaling to an array of probabilities.

        Pure numpy -- no torch dependency.

        Args:
            probs: Array of raw model probabilities.

        Returns:
            Array of calibrated probabilities.
        """
        clamped = np.clip(probs, _EPS, 1.0 - _EPS)
        logits = np.log(clamped / (1.0 - clamped))
        scaled = logits / self.temperature
        # Numerically stable sigmoid
        result: np.ndarray = np.where(
            scaled >= 0,
            1.0 / (1.0 + np.exp(-scaled)),
            np.exp(scaled) / (1.0 + np.exp(scaled)),
        )
        return result

    def save(self, path: str | Path) -> None:
        """Save temperature and config to JSON."""
        data = {"temperature": self.temperature}
        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str | Path) -> TemperatureScaler:
        """Load a TemperatureScaler from JSON."""
        data = json.loads(Path(path).read_text())
        scaler = cls(initial_temperature=float(data["temperature"]))
        return scaler


class FocalLoss:
    """Focal Loss (Lin et al. 2017) for class-imbalanced binary classification.

    ``FL(p_t) = -alpha_t * (1 - p_t)^gamma * log(p_t)``

    where p_t is the model's predicted probability for the *true* class.
    gamma=0 reduces to standard weighted BCE.
    gamma=2 (default) strongly down-weights easy, well-classified examples.

    Example::

        loss_fn = FocalLoss(gamma=2.0, alpha=0.25)
        loss = loss_fn(predictions_tensor, targets_tensor)
        # Or without torch:
        loss_val = loss_fn.compute_numpy(probs_array, labels_array)
    """

    def __init__(self, gamma: float = 2.0, alpha: float = 0.25) -> None:
        if gamma < 0:
            raise ValueError(f"gamma must be >= 0, got {gamma}")
        if not 0.0 < alpha < 1.0:
            raise ValueError(f"alpha must be in (0, 1), got {alpha}")
        self.gamma = gamma
        self.alpha = alpha

    def __call__(
        self,
        predictions: torch.Tensor,
        targets: torch.Tensor,
    ) -> torch.Tensor:
        """Compute focal loss on torch tensors.

        Args:
            predictions: Predicted probabilities, shape (N,).
            targets: Binary labels (0 or 1), shape (N,).

        Returns:
            Scalar focal loss tensor.

        Raises:
            ImportError: If torch is not installed.
        """
        _check_torch()

        # Clamp predictions for numerical stability
        p = torch.clamp(predictions, min=_EPS, max=1.0 - _EPS)

        # p_t = probability assigned to the true class
        p_t = torch.where(targets == 1, p, 1.0 - p)

        # alpha_t: alpha for positives, (1-alpha) for negatives
        alpha_t = torch.where(
            targets == 1,
            torch.tensor(self.alpha, dtype=p.dtype),
            torch.tensor(1.0 - self.alpha, dtype=p.dtype),
        )

        # Focal loss: -alpha_t * (1 - p_t)^gamma * log(p_t)
        focal_weight = (1.0 - p_t) ** self.gamma
        log_p_t = torch.log(p_t)
        loss = -alpha_t * focal_weight * log_p_t

        return loss.mean()

    def compute_numpy(self, probs: np.ndarray, labels: np.ndarray) -> float:
        """Compute focal loss using only numpy (no torch required).

        Args:
            probs: Predicted probabilities, shape (N,).
            labels: Binary labels (0 or 1), shape (N,).

        Returns:
            Mean focal loss as a float.
        """
        p = np.clip(probs, _EPS, 1.0 - _EPS)

        # p_t = probability assigned to the true class
        p_t = np.where(labels == 1, p, 1.0 - p)

        # alpha_t
        alpha_t = np.where(labels == 1, self.alpha, 1.0 - self.alpha)

        # Focal loss
        focal_weight = (1.0 - p_t) ** self.gamma
        log_p_t = np.log(p_t)
        loss = -alpha_t * focal_weight * log_p_t

        return float(loss.mean())

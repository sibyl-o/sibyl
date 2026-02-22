"""Split Conformal Prediction with finite-sample coverage guarantees.

Provides two predictors:
1. **SplitConformalPredictor** — standard split conformal with fixed alpha.
2. **AdaptiveConformalPredictor** — online alpha adjustment via ACI
   (Gibbs & Candès 2021) for non-exchangeable data streams.

Both coexist with Venn-ABERS — the strategy can use the narrower of the
two intervals, or combine them (e.g., intersect for tighter sizing).

Nonconformity scores: |p - y| for binary classification.
Quantile: ceil((n+1)(1-alpha)) / n (finite-sample valid).

Pure numpy.  No external dependencies beyond stdlib.

Usage:
    scp = SplitConformalPredictor(alpha=0.1)
    scp.fit(cal_scores, cal_labels)
    interval = scp.predict_interval(0.73)
    # interval.lower, interval.upper — 90% coverage guarantee

    acp = AdaptiveConformalPredictor(alpha_target=0.1, gamma=0.01)
    acp.fit(cal_scores, cal_labels)
    for score, label in stream:
        interval = acp.predict_interval(score)
        acp.update(score, label)  # online alpha adjustment
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConformalInterval:
    """Prediction interval from conformal prediction.

    Attributes:
        lower: Lower bound of the interval.
        upper: Upper bound of the interval.
        alpha: Miscoverage level used to compute this interval.
        quantile: The nonconformity score quantile threshold.
    """

    lower: float
    upper: float
    alpha: float
    quantile: float

    @property
    def width(self) -> float:
        return self.upper - self.lower

    @property
    def midpoint(self) -> float:
        return (self.lower + self.upper) / 2.0


class SplitConformalPredictor:
    """Split conformal predictor with finite-sample coverage guarantees.

    Given a calibration set of (score, label) pairs, computes the
    nonconformity quantile and produces prediction intervals for new scores.

    The coverage guarantee holds for any exchangeable data distribution:
        P(y ∈ C(x)) >= 1 - alpha
    """

    def __init__(self, alpha: float = 0.1) -> None:
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        self._alpha = alpha
        self._residuals: np.ndarray | None = None
        self._quantile: float = 0.0
        self._fitted = False

    @property
    def alpha(self) -> float:
        return self._alpha

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def quantile(self) -> float:
        """The nonconformity score quantile threshold."""
        return self._quantile

    def fit(self, scores: list[float], labels: list[int]) -> None:
        """Fit on a calibration set of (score, label) pairs.

        Args:
            scores: Model output probabilities.
            labels: Binary labels (0 or 1).

        Raises:
            ValueError: If inputs are invalid.
        """
        if len(scores) != len(labels):
            raise ValueError("scores and labels must have the same length")
        if len(scores) == 0:
            raise ValueError("calibration set must not be empty")

        scores_arr = np.array(scores, dtype=np.float64)
        labels_arr = np.array(labels, dtype=np.float64)

        # Nonconformity scores: |p - y|
        self._residuals = np.abs(scores_arr - labels_arr)

        # Finite-sample quantile: ceil((n+1)(1-alpha)) / n
        n = len(self._residuals)
        quantile_level = math.ceil((n + 1) * (1 - self._alpha)) / n
        quantile_level = min(quantile_level, 1.0)

        self._quantile = float(np.quantile(self._residuals, quantile_level))
        self._fitted = True

        logger.info(
            "SplitConformal fitted: n=%d, alpha=%.3f, quantile=%.4f",
            n, self._alpha, self._quantile,
        )

    def predict_interval(self, score: float) -> ConformalInterval:
        """Produce a prediction interval for a new score.

        Args:
            score: Model output probability.

        Returns:
            ConformalInterval with [score - q, score + q] clipped to [0, 1].
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")

        lower = max(0.0, score - self._quantile)
        upper = min(1.0, score + self._quantile)

        return ConformalInterval(
            lower=lower,
            upper=upper,
            alpha=self._alpha,
            quantile=self._quantile,
        )

    def predict_set(self, score: float) -> set[int]:
        """Produce a prediction set for a new score.

        Returns {0}, {1}, or {0, 1} based on whether each label falls
        within the conformal region.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_set()")

        result: set[int] = set()
        # Check if label=0 is conforming: |score - 0| <= quantile
        if abs(score) <= self._quantile:
            result.add(0)
        # Check if label=1 is conforming: |score - 1| <= quantile
        if abs(score - 1.0) <= self._quantile:
            result.add(1)

        # If empty (shouldn't happen with proper calibration), return both
        if not result:
            result = {0, 1}

        return result

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._residuals is not None
        data = {
            "type": "split_conformal",
            "alpha": self._alpha,
            "residuals": self._residuals.tolist(),
            "quantile": self._quantile,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> SplitConformalPredictor:
        data = json.loads(path.read_text())
        pred = cls(alpha=data["alpha"])
        pred._residuals = np.array(data["residuals"])
        pred._quantile = data["quantile"]
        pred._fitted = True
        return pred


class AdaptiveConformalPredictor:
    """Adaptive Conformal Inference (ACI) for non-exchangeable streams.

    Adjusts alpha online so empirical coverage tracks the target rate
    even under distribution shift:

        alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target)

    where err_t = 1 if y_t ∉ C_t(x_t), else 0.

    Implements the SettlementSubscriber protocol for integration with
    Sibyl's SettlementBus.
    """

    def __init__(
        self,
        alpha_target: float = 0.1,
        gamma: float = 0.01,
        alpha_min: float = 0.01,
        alpha_max: float = 0.50,
    ) -> None:
        if not 0.0 < alpha_target < 1.0:
            raise ValueError("alpha_target must be in (0, 1)")
        if gamma <= 0:
            raise ValueError("gamma must be > 0")
        if not 0.0 < alpha_min < alpha_max < 1.0:
            raise ValueError("need 0 < alpha_min < alpha_max < 1")

        self._alpha_target = alpha_target
        self._gamma = gamma
        self._alpha_min = alpha_min
        self._alpha_max = alpha_max

        # Current adaptive alpha (starts at target)
        self._alpha: float = alpha_target

        # Calibration state (from fit)
        self._residuals: np.ndarray | None = None
        self._fitted = False

        # Online tracking
        self._n_updates: int = 0
        self._n_errors: int = 0

    @property
    def alpha(self) -> float:
        """Current adaptive alpha level."""
        return self._alpha

    @property
    def alpha_target(self) -> float:
        return self._alpha_target

    @property
    def fitted(self) -> bool:
        return self._fitted

    @property
    def empirical_coverage(self) -> float:
        """Empirical coverage rate from online updates."""
        if self._n_updates == 0:
            return 1.0 - self._alpha_target
        return 1.0 - (self._n_errors / self._n_updates)

    def fit(self, scores: list[float], labels: list[int]) -> None:
        """Fit on a calibration set (same as SplitConformal).

        Args:
            scores: Model output probabilities.
            labels: Binary labels (0 or 1).
        """
        if len(scores) != len(labels):
            raise ValueError("scores and labels must have the same length")
        if len(scores) == 0:
            raise ValueError("calibration set must not be empty")

        scores_arr = np.array(scores, dtype=np.float64)
        labels_arr = np.array(labels, dtype=np.float64)

        self._residuals = np.abs(scores_arr - labels_arr)
        self._fitted = True
        self._alpha = self._alpha_target

        logger.info(
            "AdaptiveConformal fitted: n=%d, alpha_target=%.3f, gamma=%.4f",
            len(scores), self._alpha_target, self._gamma,
        )

    def predict_interval(self, score: float) -> ConformalInterval:
        """Produce a prediction interval using current adaptive alpha.

        Args:
            score: Model output probability.

        Returns:
            ConformalInterval with adaptive coverage.
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before predict_interval()")
        assert self._residuals is not None

        # Compute quantile at current alpha
        n = len(self._residuals)
        quantile_level = math.ceil((n + 1) * (1 - self._alpha)) / n
        quantile_level = min(quantile_level, 1.0)
        q = float(np.quantile(self._residuals, quantile_level))

        lower = max(0.0, score - q)
        upper = min(1.0, score + q)

        return ConformalInterval(
            lower=lower,
            upper=upper,
            alpha=self._alpha,
            quantile=q,
        )

    def update(self, score: float, label: int) -> None:
        """Update alpha based on whether the prediction interval covered y.

        Call this AFTER observing the true label for a prediction.

        Args:
            score: The predicted probability.
            label: The true binary label (0 or 1).
        """
        if not self._fitted:
            raise RuntimeError("must call fit() before update()")

        # Check if the interval would have covered the true label
        interval = self.predict_interval(score)
        err = 1 if (label < interval.lower or label > interval.upper) else 0

        # ACI update: alpha_{t+1} = alpha_t + gamma * (err_t - alpha_target)
        self._alpha += self._gamma * (err - self._alpha_target)
        self._alpha = max(self._alpha_min, min(self._alpha_max, self._alpha))

        self._n_updates += 1
        self._n_errors += err

        # Also update residuals with new observation (sliding calibration)
        assert self._residuals is not None
        new_residual = abs(score - label)
        self._residuals = np.append(self._residuals, new_residual)

    def on_settlement(self, event: Any) -> None:
        """SettlementBus subscriber protocol.

        Extracts predicted probability and outcome from settlement event
        and calls update().
        """
        predicted_prob = getattr(event, "predicted_prob", None)
        outcome = getattr(event, "outcome", None)

        if predicted_prob is None or outcome is None:
            return

        self.update(float(predicted_prob), int(outcome))

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        if not self._fitted:
            raise RuntimeError("must call fit() before save()")
        assert self._residuals is not None
        data = {
            "type": "adaptive_conformal",
            "alpha_target": self._alpha_target,
            "gamma": self._gamma,
            "alpha_min": self._alpha_min,
            "alpha_max": self._alpha_max,
            "alpha_current": self._alpha,
            "residuals": self._residuals.tolist(),
            "n_updates": self._n_updates,
            "n_errors": self._n_errors,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> AdaptiveConformalPredictor:
        data = json.loads(path.read_text())
        pred = cls(
            alpha_target=data["alpha_target"],
            gamma=data["gamma"],
            alpha_min=data["alpha_min"],
            alpha_max=data["alpha_max"],
        )
        pred._residuals = np.array(data["residuals"])
        pred._alpha = data["alpha_current"]
        pred._n_updates = data.get("n_updates", 0)
        pred._n_errors = data.get("n_errors", 0)
        pred._fitted = True
        return pred

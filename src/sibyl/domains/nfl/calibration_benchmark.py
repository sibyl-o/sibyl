"""Calibration benchmark for NFL win probability models.

Compares multiple models using reliability diagrams and ECE/MCE metrics.
Uses calibration_metrics module for Brier score and ECE computation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

from sibyl.learning.calibration_metrics import brier_score, expected_calibration_error
from sibyl.monitoring.scoreboard_metrics import (
    bootstrap_brier_ci,
    log_loss,
    reliability_diagram_data,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BenchmarkConfig:
    """Configuration for calibration benchmark evaluation."""

    n_bins: int = 10
    bootstrap_n: int = 1000
    confidence_level: float = 0.95


@dataclass
class CalibrationScore:
    """Calibration evaluation result for a single model."""

    model_name: str
    n_predictions: int
    ece: float
    mce: float
    brier: float
    log_loss: float
    reliability_bins: list[tuple[float, float, int]] = field(default_factory=list)
    ci_lower: float = 0.0
    ci_upper: float = 0.0


class CalibrationBenchmark:
    """Benchmark harness for comparing model calibration quality."""

    def __init__(self, config: BenchmarkConfig | None = None) -> None:
        self._config = config or BenchmarkConfig()

    def evaluate_model(
        self,
        predictions: np.ndarray,
        outcomes: np.ndarray,
        *,
        name: str = "",
    ) -> CalibrationScore:
        """Evaluate a single model's calibration.

        Computes ECE, MCE, Brier score, log-loss, reliability bins,
        and bootstrap confidence interval on Brier score.
        """
        predictions = np.asarray(predictions, dtype=float)
        outcomes = np.asarray(outcomes, dtype=float)

        n = len(predictions)
        if n == 0:
            return CalibrationScore(
                model_name=name,
                n_predictions=0,
                ece=0.0,
                mce=0.0,
                brier=0.0,
                log_loss=0.0,
                reliability_bins=[],
                ci_lower=0.0,
                ci_upper=0.0,
            )

        ece = self._compute_ece(predictions, outcomes)
        mce = self._compute_mce(predictions, outcomes)
        brier = brier_score(outcomes, predictions)
        ll = self._compute_log_loss(predictions, outcomes)
        bins = self.reliability_diagram_data(predictions, outcomes)
        ci_lower, ci_upper = self.bootstrap_brier(predictions, outcomes)

        logger.info(
            "Model '%s': Brier=%.4f ECE=%.4f MCE=%.4f LogLoss=%.4f (n=%d)",
            name,
            brier,
            ece,
            mce,
            ll,
            n,
        )

        return CalibrationScore(
            model_name=name,
            n_predictions=n,
            ece=ece,
            mce=mce,
            brier=brier,
            log_loss=ll,
            reliability_bins=bins,
            ci_lower=ci_lower,
            ci_upper=ci_upper,
        )

    def compare_models(
        self,
        models: dict[str, tuple[np.ndarray, np.ndarray]],
    ) -> list[CalibrationScore]:
        """Compare multiple models, returning results sorted by Brier score.

        Parameters
        ----------
        models : dict mapping model name to (predictions, outcomes) tuples.
        """
        scores = [
            self.evaluate_model(preds, outs, name=name) for name, (preds, outs) in models.items()
        ]
        scores.sort(key=lambda s: s.brier)
        return scores

    def reliability_diagram_data(
        self,
        predictions: np.ndarray,
        outcomes: np.ndarray,
    ) -> list[tuple[float, float, int]]:
        """Bin predictions and compute per-bin calibration statistics.

        Returns list of (mean_predicted, mean_actual, count) tuples.
        Only non-empty bins are included. Delegates to the promoted shared
        helper (``monitoring.scoreboard_metrics``) — single source of truth.
        """
        return reliability_diagram_data(outcomes, predictions, n_bins=self._config.n_bins)

    def bootstrap_brier(
        self,
        predictions: np.ndarray,
        outcomes: np.ndarray,
    ) -> tuple[float, float]:
        """Bootstrap confidence interval on Brier score.

        Returns (ci_lower, ci_upper) at the configured confidence level.
        Delegates to the promoted shared helper with the historical seed (42)
        so results are byte-identical to the pre-promotion implementation.
        """
        return bootstrap_brier_ci(
            outcomes,
            predictions,
            bootstrap_n=self._config.bootstrap_n,
            seed=42,
            confidence=self._config.confidence_level,
        )

    def _compute_ece(self, predictions: np.ndarray, outcomes: np.ndarray) -> float:
        """Delegate to calibration_metrics.expected_calibration_error."""
        return expected_calibration_error(outcomes, predictions, n_bins=self._config.n_bins)

    def _compute_mce(self, predictions: np.ndarray, outcomes: np.ndarray) -> float:
        """Maximum Calibration Error: max |predicted - actual| across bins."""
        predictions = np.asarray(predictions, dtype=float)
        outcomes = np.asarray(outcomes, dtype=float)
        n_bins = self._config.n_bins
        boundaries = np.linspace(0, 1, n_bins + 1)

        max_error = 0.0
        for i in range(n_bins):
            lo, hi = boundaries[i], boundaries[i + 1]
            if i == n_bins - 1:
                mask = (predictions >= lo) & (predictions <= hi)
            else:
                mask = (predictions >= lo) & (predictions < hi)
            if mask.sum() > 0:
                avg_pred = float(predictions[mask].mean())
                avg_actual = float(outcomes[mask].mean())
                max_error = max(max_error, abs(avg_pred - avg_actual))
        return max_error

    def _compute_log_loss(self, predictions: np.ndarray, outcomes: np.ndarray) -> float:
        """Binary log-loss with clipping to avoid log(0).

        Delegates to the promoted shared ``log_loss`` helper.
        """
        return log_loss(outcomes, predictions)

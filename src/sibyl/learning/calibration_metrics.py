"""Calibration metrics for probability model evaluation.

Brier score and Expected Calibration Error (ECE) for selecting
models by calibration quality rather than raw accuracy. Walsh & Joshi
(2024) show betting P&L is a proper scoring rule rewarding calibration.

Reference: SSRN #5 — calibration beats accuracy for model selection.
"""

from __future__ import annotations

import numpy as np


def brier_score(y_true: np.ndarray, y_prob: np.ndarray) -> float:
    """Brier score: mean squared error of probability predictions.

    Lower is better. 0.0 = perfect, 0.25 = random coin-flip baseline.
    """
    return float(np.mean((np.asarray(y_prob) - np.asarray(y_true)) ** 2))


def expected_calibration_error(
    y_true: np.ndarray,
    y_prob: np.ndarray,
    n_bins: int = 10,
) -> float:
    """Expected Calibration Error (ECE).

    Measures the gap between predicted probabilities and actual outcomes
    across probability bins. 0.0 = perfectly calibrated.
    """
    y_true = np.asarray(y_true, dtype=float)
    y_prob = np.asarray(y_prob, dtype=float)
    n = len(y_true)
    if n == 0:
        return 0.0

    bin_boundaries = np.linspace(0, 1, n_bins + 1)
    ece = 0.0
    for i in range(n_bins):
        lo, hi = bin_boundaries[i], bin_boundaries[i + 1]
        if i == n_bins - 1:
            mask = (y_prob >= lo) & (y_prob <= hi)
        else:
            mask = (y_prob >= lo) & (y_prob < hi)
        count = mask.sum()
        if count > 0:
            avg_confidence = float(y_prob[mask].mean())
            avg_accuracy = float(y_true[mask].mean())
            ece += count * abs(avg_accuracy - avg_confidence)
    return ece / n

"""Non-Negative Least Squares (NNLS) signal combiner.

NNLS with theoretical sign constraints: +0.2 Sharpe, +0.3 Sortino
over unconstrained regression. Feature selection > model selection.

Reference: Quantocracy #7 — NNLS + sign constraints.
"""

from __future__ import annotations

import numpy as np


class NNLSCombiner:
    """Non-negative least squares signal combiner.

    Fits weights such that all weights >= 0 and weights sum to 1.
    Ensures theoretically motivated sign constraints.

    Usage::

        combiner = NNLSCombiner()
        weights = combiner.fit(X_signals, y_target)
        combined = X_signals @ weights
    """

    def fit(self, X: np.ndarray, y: np.ndarray) -> np.ndarray:
        """Fit non-negative weights to combine signals.

        Args:
            X: (N, K) signal matrix (K signals, N observations).
            y: (N,) target vector.

        Returns:
            (K,) weight vector, non-negative, summing to 1.0.
        """
        from scipy.optimize import nnls

        weights, _ = nnls(X, y)

        # Normalize to sum to 1
        total = weights.sum()
        if total > 1e-10:
            weights = weights / total
        else:
            # Fallback: equal weight
            weights = np.ones(X.shape[1]) / X.shape[1]

        return weights  # type: ignore[no-any-return]

"""Bonferroni-corrected feature pre-screening.

Univariate significance per feature with Bonferroni correction
(p < 0.05/N). Features must also show consistent directional
predictiveness across time periods.

Reference: r/algotrading #11 — univariate + Bonferroni + direction.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class BonferroniScreenConfig:
    """Configuration for Bonferroni pre-screening."""

    alpha: float = 0.05
    min_periods: int = 3
    require_consistent_direction: bool = True


class BonferroniScreen:
    """Bonferroni-corrected univariate feature pre-screener.

    For each feature: compute Spearman rank correlation with target,
    apply Bonferroni correction (p_adj = p * N), keep features where
    p_adj < alpha. Optionally require consistent sign across time splits.
    """

    def __init__(self, config: BonferroniScreenConfig | None = None) -> None:
        self._config = config or BonferroniScreenConfig()

    def screen(
        self,
        X: np.ndarray,
        y: np.ndarray,
        feature_names: list[str],
    ) -> list[str]:
        """Screen features by univariate significance with Bonferroni correction.

        Args:
            X: (N, P) feature matrix.
            y: (N,) target vector.
            feature_names: P feature names.

        Returns:
            Feature names that pass the screen.
        """
        from scipy.stats import spearmanr

        n_features = X.shape[1]
        surviving: list[str] = []

        for j in range(n_features):
            col = X[:, j]
            # Skip features with no variance
            if np.std(col) < 1e-10:
                continue

            # Handle NaN — use only valid pairs
            valid = ~(np.isnan(col) | np.isnan(y))
            if valid.sum() < 20:
                continue

            rho, p_value = spearmanr(col[valid], y[valid])

            # Bonferroni correction
            p_adj = p_value * n_features
            if p_adj >= self._config.alpha:
                continue

            # Direction consistency check
            if self._config.require_consistent_direction:
                if not self._check_direction(col[valid], y[valid], rho):
                    continue

            surviving.append(feature_names[j])

        logger.info(
            "Bonferroni screen: %d/%d features survived (alpha=%.3f)",
            len(surviving),
            n_features,
            self._config.alpha,
        )
        return surviving

    def _check_direction(
        self,
        col: np.ndarray,
        y: np.ndarray,
        overall_rho: float,
    ) -> bool:
        """Check that correlation sign is consistent across time splits."""
        n = len(col)
        n_periods = self._config.min_periods
        chunk_size = n // n_periods
        if chunk_size < 10:
            return True  # Not enough data for direction check

        signs = []
        for i in range(n_periods):
            start = i * chunk_size
            end = start + chunk_size if i < n_periods - 1 else n
            chunk_col = col[start:end]
            chunk_y = y[start:end]
            if np.std(chunk_col) < 1e-10:
                continue
            from scipy.stats import spearmanr

            rho, _ = spearmanr(chunk_col, chunk_y)
            signs.append(1 if rho > 0 else -1)

        if not signs:
            return True

        # All periods should have same sign as overall
        expected_sign = 1 if overall_rho > 0 else -1
        return all(s == expected_sign for s in signs)

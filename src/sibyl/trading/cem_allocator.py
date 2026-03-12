"""Cross-Entropy Method (CEM) portfolio allocator.

CEM iteratively samples candidate weight vectors, evaluates Sharpe ratio,
keeps top elite fraction, and updates the sampling distribution parameters.
More stable than gradient-based methods (PPO) for portfolio allocation.

Reference: Quantocracy #4 — CEM beats PPO (Sharpe 1.02 vs 0.78).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class CEMAllocatorConfig:
    """Configuration for CEM portfolio allocation."""

    population_size: int = 100
    elite_fraction: float = 0.2
    n_iterations: int = 50
    risk_free_rate: float = 0.0
    overfit_threshold: float = 2.5  # train/val Sharpe ratio warning


class CEMAllocator:
    """Cross-Entropy Method portfolio allocator.

    Samples weight vectors from a Dirichlet distribution, evaluates
    portfolio Sharpe ratios, keeps the elite fraction, and updates
    the Dirichlet concentration parameters to converge on optimal weights.

    Usage::

        allocator = CEMAllocator(CEMAllocatorConfig())
        weights = allocator.allocate(returns_matrix)
    """

    def __init__(self, config: CEMAllocatorConfig | None = None) -> None:
        self._config = config or CEMAllocatorConfig()

    def allocate(
        self,
        returns: np.ndarray,
        val_returns: np.ndarray | None = None,
    ) -> np.ndarray:
        """Find optimal portfolio weights via CEM.

        Args:
            returns: (T, N) matrix of asset returns (T observations, N assets).
            val_returns: Optional validation returns for overfit diagnostic.

        Returns:
            (N,) weight vector summing to 1.0 (long-only).
        """
        n_assets = returns.shape[1]
        n_elite = max(1, int(self._config.population_size * self._config.elite_fraction))

        # Initialize Dirichlet concentration (uniform)
        alpha = np.ones(n_assets)

        rng = np.random.default_rng(42)
        best_weights = np.ones(n_assets) / n_assets

        for _ in range(self._config.n_iterations):
            # Sample weight vectors from Dirichlet
            candidates = rng.dirichlet(alpha, size=self._config.population_size)

            # Evaluate Sharpe ratio for each candidate
            sharpes = np.array([self._sharpe(returns, w) for w in candidates])

            # Select elite
            elite_idx = np.argsort(sharpes)[-n_elite:]
            elite_weights = candidates[elite_idx]

            # Update Dirichlet concentration from elite mean
            elite_mean = elite_weights.mean(axis=0)
            elite_mean = np.clip(elite_mean, 1e-6, None)
            # Scale concentration to tighten distribution
            alpha = elite_mean * n_assets * 2.0

            best_weights = elite_mean / elite_mean.sum()

        # Overfit diagnostic
        if val_returns is not None:
            train_sr = self._sharpe(returns, best_weights)
            val_sr = self._sharpe(val_returns, best_weights)
            if val_sr > 1e-10:
                ratio = train_sr / val_sr
                if ratio > self._config.overfit_threshold:
                    logger.warning(
                        "CEM overfit: train/val Sharpe %.2f/%.2f = %.1f× (threshold %.1f×)",
                        train_sr,
                        val_sr,
                        ratio,
                        self._config.overfit_threshold,
                    )

        return best_weights  # type: ignore[no-any-return]

    def _sharpe(self, returns: np.ndarray, weights: np.ndarray) -> float:
        """Compute annualized Sharpe ratio for a weight vector."""
        port_returns = returns @ weights
        excess = port_returns - self._config.risk_free_rate / 252.0
        mu = excess.mean()
        sigma = excess.std()
        if sigma < 1e-10:
            return 0.0
        return float(mu / sigma * math.sqrt(252))

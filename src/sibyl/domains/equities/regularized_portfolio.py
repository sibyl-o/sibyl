"""Ridge-regularized long-short portfolio optimizer with transaction cost awareness.

Penalizes large position changes to reduce turnover while maintaining
dollar-neutral quintile-based long-short construction.

Key ideas:
    - Quintile sorting assigns tickers to long (top) and short (bottom) sides
    - Raw weights proportional to |score - median| within each side
    - Closed-form ridge + turnover regularization shrinks toward previous weights
    - Clipping enforces per-position min/max constraints, then rescales

Academic basis:
    DeMiguel, Garlappi & Uppal (2009) "Optimal Versus Naive Diversification" (RFS)
    Grinold & Kahn (2000) "Active Portfolio Management" — turnover penalty framework
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RegularizedPortfolioConfig:
    """Configuration for regularized portfolio construction."""

    n_quintiles: int = 5
    long_quintile: int = 4  # top quintile (0-indexed)
    short_quintile: int = 0  # bottom quintile
    lambda_turnover: float = 0.01  # turnover penalty
    lambda_ridge: float = 0.001  # L2 regularization on weights
    max_weight: float = 0.10
    min_weight: float = 0.005
    cost_bps: float = 10.0  # round-trip cost in basis points


@dataclass
class PortfolioResult:
    """Result of portfolio optimization."""

    weights: dict[str, float]  # ticker -> signed weight (positive=long, negative=short)
    long_tickers: list[str] = field(default_factory=list)
    short_tickers: list[str] = field(default_factory=list)
    gross_exposure: float = 0.0  # sum of |weights|
    net_exposure: float = 0.0  # sum of weights
    turnover: float = 0.0  # sum of |w_new - w_old| vs previous weights
    estimated_cost: float = 0.0  # turnover * cost_bps / 10000


class RegularizedPortfolioBuilder:
    """Builds regularized long-short portfolios from alpha scores."""

    def __init__(self, config: RegularizedPortfolioConfig | None = None) -> None:
        self.config = config or RegularizedPortfolioConfig()

    def compute_weights(
        self,
        scores: dict[str, float],
        *,
        prev_weights: dict[str, float] | None = None,
    ) -> PortfolioResult:
        """Compute portfolio weights from alpha scores.

        Parameters
        ----------
        scores : dict[str, float]
            Ticker -> alpha score mapping.
        prev_weights : dict[str, float] | None
            Previous portfolio weights for turnover regularization.

        Returns
        -------
        PortfolioResult
            Optimized portfolio with weights, exposures, and cost estimates.
        """
        if not scores:
            return PortfolioResult(weights={})

        long_tickers, short_tickers = self._assign_sides(scores)

        if not long_tickers and not short_tickers:
            return PortfolioResult(weights={})

        # All active tickers: long first, then short
        all_tickers = long_tickers + short_tickers
        n_long = len(long_tickers)

        # Compute raw weights proportional to |score - median| within each side
        all_scores = np.array([scores[t] for t in scores])
        median_score = float(np.median(all_scores))

        raw = np.zeros(len(all_tickers))
        # Long side: positive weights
        if long_tickers:
            long_deviations = np.array(
                [abs(scores[t] - median_score) for t in long_tickers]
            )
            total = long_deviations.sum()
            if total > 0:
                raw[:n_long] = long_deviations / total * 0.5
            else:
                raw[:n_long] = 0.5 / n_long

        # Short side: negative weights
        if short_tickers:
            n_short = len(short_tickers)
            short_deviations = np.array(
                [abs(scores[t] - median_score) for t in short_tickers]
            )
            total = short_deviations.sum()
            if total > 0:
                raw[n_long:] = -(short_deviations / total * 0.5)
            else:
                raw[n_long:] = -(0.5 / n_short)

        # Build previous weights vector aligned to all_tickers
        if prev_weights is not None:
            prev_arr = np.array([prev_weights.get(t, 0.0) for t in all_tickers])
        else:
            prev_arr = np.zeros(len(all_tickers))

        # Regularize
        optimized = self._regularize(raw, prev_arr)

        # Clip and normalize (preserving signs)
        optimized = self._clip_and_normalize(optimized)

        # Build result dict
        weights = {t: float(optimized[i]) for i, t in enumerate(all_tickers)}

        # Compute turnover and cost
        if prev_weights is not None:
            cost = self._apply_costs(weights, prev_weights)
            turnover = sum(
                abs(weights.get(t, 0.0) - prev_weights.get(t, 0.0))
                for t in set(weights) | set(prev_weights)
            )
        else:
            cost = 0.0
            turnover = 0.0

        gross = sum(abs(w) for w in weights.values())
        net = sum(weights.values())

        return PortfolioResult(
            weights=weights,
            long_tickers=long_tickers,
            short_tickers=short_tickers,
            gross_exposure=gross,
            net_exposure=net,
            turnover=turnover,
            estimated_cost=cost,
        )

    def _assign_sides(
        self, scores: dict[str, float]
    ) -> tuple[list[str], list[str]]:
        """Assign tickers to long/short sides via quintile sorting.

        Returns
        -------
        tuple[list[str], list[str]]
            (long_tickers, short_tickers) sorted by score descending/ascending.
        """
        cfg = self.config
        sorted_tickers = sorted(scores.keys(), key=lambda t: scores[t])
        n = len(sorted_tickers)

        if n < cfg.n_quintiles:
            # Not enough tickers for quintile sorting — use top/bottom halves
            mid = n // 2
            if mid == 0:
                return sorted_tickers[-1:], []
            return sorted_tickers[mid:], sorted_tickers[:mid]

        # Assign quintile indices
        quintile_size = n / cfg.n_quintiles
        long_tickers = []
        short_tickers = []
        for i, t in enumerate(sorted_tickers):
            q = int(i / quintile_size)
            q = min(q, cfg.n_quintiles - 1)  # clamp last element
            if q == cfg.long_quintile:
                long_tickers.append(t)
            elif q == cfg.short_quintile:
                short_tickers.append(t)

        return long_tickers, short_tickers

    def _regularize(
        self, raw_weights: np.ndarray, prev_weights: np.ndarray
    ) -> np.ndarray:
        """Apply ridge + turnover regularization.

        Closed-form solution:
            w_opt = (w_raw + lambda_turnover * w_prev) / (1 + lambda_ridge + lambda_turnover)

        When prev_weights are all zero (no prior portfolio), this simplifies to
        pure ridge shrinkage toward zero.
        """
        cfg = self.config
        lam_t = cfg.lambda_turnover
        lam_r = cfg.lambda_ridge

        # If prev_weights are all zero, skip turnover penalty
        if np.allclose(prev_weights, 0.0):
            lam_t = 0.0

        w_opt = (raw_weights + lam_t * prev_weights) / (1.0 + lam_r + lam_t)
        return w_opt

    def _clip_and_normalize(self, weights: np.ndarray) -> np.ndarray:
        """Clip per-position weights and rescale to gross_exposure = 1.0.

        Iterates clip-then-normalize until all constraints are satisfied,
        since normalization can push weights outside [min, max] bounds.
        """
        cfg = self.config
        signs = np.sign(weights)
        magnitudes = np.abs(weights)

        for _ in range(20):  # converges in 2-3 iterations typically
            magnitudes = np.clip(magnitudes, cfg.min_weight, cfg.max_weight)
            total = magnitudes.sum()
            if total > 0:
                magnitudes = magnitudes / total
            # Check convergence: all within bounds
            if np.all(magnitudes >= cfg.min_weight - 1e-12) and np.all(
                magnitudes <= cfg.max_weight + 1e-12
            ):
                break

        return signs * magnitudes

    def _apply_costs(
        self, weights: dict[str, float], prev_weights: dict[str, float]
    ) -> float:
        """Estimate transaction costs from turnover.

        Returns
        -------
        float
            Estimated cost as a fraction of portfolio value.
        """
        all_tickers = set(weights) | set(prev_weights)
        turnover = sum(
            abs(weights.get(t, 0.0) - prev_weights.get(t, 0.0))
            for t in all_tickers
        )
        return turnover * self.config.cost_bps / 10_000.0

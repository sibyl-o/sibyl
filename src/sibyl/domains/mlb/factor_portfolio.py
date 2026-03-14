"""Factor portfolio for MLB sub-strategy diversification.

Combines 4 uncorrelated MLB sub-strategies (pitching mismatch, bullpen
fatigue, weather edge, park factor) into a diversified portfolio using
inverse-volatility weighting with correlation penalty.

The diversification ratio (weighted average vol / portfolio vol) measures
how effectively the portfolio exploits low cross-factor correlation.  A
ratio of 1.0 means no diversification benefit; higher values indicate
greater benefit from combining uncorrelated signals.

Reference:
    Choueifaty, Y. and Coignard, Y. (2008). "Toward Maximum
    Diversification." *Journal of Portfolio Management*, 35(1), 40-51.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class MLBFactorPortfolioConfig:
    """Configuration for MLB factor portfolio construction."""

    factor_names: tuple[str, ...] = (
        "pitching_mismatch",
        "bullpen_fatigue",
        "weather_edge",
        "park_factor",
    )
    min_correlation: float = -0.3
    max_correlation: float = 0.5
    rebalance_window: int = 30
    min_sharpe: float = 0.0
    equal_weight_fallback: bool = True


@dataclass
class MLBFactorResult:
    """Result of factor portfolio construction."""

    factor_weights: dict[str, float] = field(default_factory=dict)
    pairwise_correlations: dict[tuple[str, str], float] = field(default_factory=dict)
    diversification_ratio: float = 1.0
    factor_sharpes: dict[str, float] = field(default_factory=dict)
    n_active_factors: int = 0


_ANNUALIZATION = np.sqrt(252)


class MLBFactorPortfolio:
    """Construct a diversified portfolio from MLB sub-strategy factor returns.

    Uses inverse-volatility weighting adjusted by a correlation penalty
    to maximize diversification across factors.  Factors whose Sharpe
    ratio falls below ``config.min_sharpe`` are excluded (unless all
    factors are excluded, in which case ``equal_weight_fallback`` applies).

    Parameters
    ----------
    config : MLBFactorPortfolioConfig | None
        Portfolio construction parameters.  Uses defaults when *None*.
    """

    def __init__(self, config: MLBFactorPortfolioConfig | None = None) -> None:
        self.config = config or MLBFactorPortfolioConfig()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def build(self, factor_returns: dict[str, np.ndarray]) -> MLBFactorResult:
        """Build the factor portfolio from historical return arrays.

        Parameters
        ----------
        factor_returns
            Mapping of factor name to 1-D numpy array of daily returns.

        Returns
        -------
        MLBFactorResult
            Weights, correlations, diversification ratio, and diagnostics.
        """
        if not factor_returns:
            logger.warning("factor_portfolio.empty_input")
            return MLBFactorResult()

        correlations = self._compute_pairwise_correlations(factor_returns)
        sharpes = self._compute_sharpes(factor_returns)
        weights = self._compute_weights(sharpes, correlations)
        div_ratio = self._compute_diversification_ratio(weights, factor_returns)

        n_active = sum(1 for w in weights.values() if w > 0.0)

        logger.info(
            "factor_portfolio.built",
            n_active=n_active,
            div_ratio=round(div_ratio, 4),
            weights={k: round(v, 4) for k, v in weights.items()},
        )

        return MLBFactorResult(
            factor_weights=weights,
            pairwise_correlations=correlations,
            diversification_ratio=div_ratio,
            factor_sharpes=sharpes,
            n_active_factors=n_active,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _compute_pairwise_correlations(
        self,
        factor_returns: dict[str, np.ndarray],
    ) -> dict[tuple[str, str], float]:
        """Compute Pearson correlations for every factor pair.

        Pairs are stored in sorted-name order so that ``(A, B)`` is the
        canonical key (no duplicate ``(B, A)``).
        """
        names = sorted(factor_returns.keys())
        result: dict[tuple[str, str], float] = {}

        for a, b in itertools.combinations(names, 2):
            arr_a = factor_returns[a]
            arr_b = factor_returns[b]
            min_len = min(len(arr_a), len(arr_b))

            if min_len < 2:
                result[(a, b)] = 0.0
                continue

            arr_a = arr_a[:min_len]
            arr_b = arr_b[:min_len]

            std_a = float(np.std(arr_a))
            std_b = float(np.std(arr_b))

            if std_a < 1e-12 or std_b < 1e-12:
                result[(a, b)] = 0.0
                continue

            corr_matrix = np.corrcoef(arr_a, arr_b)
            corr_val = float(corr_matrix[0, 1])

            # Clamp NaN / inf to 0
            if not np.isfinite(corr_val):
                corr_val = 0.0

            result[(a, b)] = corr_val

        return result

    def _compute_sharpes(
        self,
        factor_returns: dict[str, np.ndarray],
    ) -> dict[str, float]:
        """Annualised Sharpe ratio for each factor (mean / std * sqrt(252))."""
        sharpes: dict[str, float] = {}

        for name, returns in factor_returns.items():
            if len(returns) < 2:
                sharpes[name] = 0.0
                continue

            mean = float(np.mean(returns))
            std = float(np.std(returns, ddof=1))

            if std < 1e-12:
                sharpes[name] = 0.0
            else:
                sharpes[name] = (mean / std) * float(_ANNUALIZATION)

        return sharpes

    def _compute_weights(
        self,
        sharpes: dict[str, float],
        correlations: dict[tuple[str, str], float],
    ) -> dict[str, float]:
        """Inverse-vol weighting with correlation penalty.

        Steps:
        1. Filter factors whose Sharpe >= ``min_sharpe``.
        2. Assign base weight proportional to 1 / (1 + |avg_abs_corr|).
        3. Multiply by (1 - avg_abs_corr_with_others) as penalty.
        4. Normalise so weights sum to 1.

        If no factor passes the Sharpe filter and ``equal_weight_fallback``
        is enabled, all factors receive equal weight.
        """
        all_names = list(sharpes.keys())
        active = [n for n in all_names if sharpes.get(n, 0.0) >= self.config.min_sharpe]

        if not active:
            if self.config.equal_weight_fallback and all_names:
                w = 1.0 / len(all_names)
                return {n: w for n in all_names}
            return {n: 0.0 for n in all_names}

        # Average absolute correlation of each factor with all others
        avg_abs_corr: dict[str, float] = {}
        for name in active:
            abs_corrs: list[float] = []
            for other in active:
                if other == name:
                    continue
                pair = tuple(sorted([name, other]))
                corr = correlations.get(pair, 0.0)  # type: ignore[arg-type]
                abs_corrs.append(abs(corr))
            avg_abs_corr[name] = float(np.mean(abs_corrs)) if abs_corrs else 0.0

        # Raw weight: inverse correlation penalty
        raw: dict[str, float] = {}
        for name in active:
            penalty = 1.0 - avg_abs_corr[name]
            # Clamp penalty to a small positive floor
            penalty = max(penalty, 0.05)
            raw[name] = penalty

        total = sum(raw.values())

        if total < 1e-12:
            if self.config.equal_weight_fallback:
                w = 1.0 / len(active)
                weights = {n: w for n in active}
            else:
                weights = {n: 0.0 for n in active}
        else:
            weights = {n: raw[n] / total for n in active}

        # Include zero-weight entries for inactive factors
        for name in all_names:
            if name not in weights:
                weights[name] = 0.0

        return weights

    def _compute_diversification_ratio(
        self,
        weights: dict[str, float],
        factor_returns: dict[str, np.ndarray],
    ) -> float:
        """Diversification ratio = weighted avg vol / portfolio vol.

        A ratio > 1 indicates diversification benefit.  A ratio of 1
        means the portfolio is a single concentrated bet.
        """
        active_names = [n for n in weights if weights[n] > 1e-12]

        if len(active_names) < 1:
            return 1.0

        # Align arrays to the shortest common length
        min_len = min(len(factor_returns[n]) for n in active_names)
        if min_len < 2:
            return 1.0

        vols: dict[str, float] = {}
        for name in active_names:
            std = float(np.std(factor_returns[name][:min_len], ddof=1))
            vols[name] = std

        # Weighted average volatility (numerator)
        weighted_avg_vol = sum(weights[n] * vols[n] for n in active_names)

        # Portfolio volatility (denominator): w'Cw
        n = len(active_names)
        w_arr = np.array([weights[name] for name in active_names])
        ret_matrix = np.column_stack(
            [factor_returns[name][:min_len] for name in active_names],
        )
        cov = np.cov(ret_matrix, rowvar=False, ddof=1)

        if n == 1:
            # Single factor — no diversification
            return 1.0

        port_var = float(w_arr @ cov @ w_arr)

        if port_var < 1e-18:
            return 1.0

        port_vol = float(np.sqrt(port_var))

        if port_vol < 1e-12:
            return 1.0

        return weighted_avg_vol / port_vol

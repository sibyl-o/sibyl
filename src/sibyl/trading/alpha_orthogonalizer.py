"""Alpha orthogonalization — neutralize common factor exposure.

Before combining multiple alpha signals (equities model, options flow,
momentum, etc.), we strip shared factor exposure via cross-sectional
regression against Fama-French 5 + momentum.  The residual is "pure"
idiosyncratic alpha that can be combined without double-counting.

This is the standard approach at multi-factor quant firms: alphas are
first orthogonalized, then combined via inverse-variance weighting.

Usage:
    orth = AlphaOrthogonalizer()
    pure_alpha = orth.orthogonalize(
        raw_scores={"AAPL": 0.72, "MSFT": 0.65, ...},
        factor_betas=factor_beta_df,  # (ticker x factor) DataFrame
        factor_returns=factor_cum_df,  # (factor,) Series
    )
    # pure_alpha: {"AAPL": 0.12, "MSFT": 0.08, ...} (factor-neutral)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OrthogonalizedAlpha:
    """Result of alpha orthogonalization."""

    scores: dict[str, float]           # ticker -> pure alpha score
    factor_exposure_removed: dict[str, float]  # factor -> exposure stripped
    r_squared: float                   # fraction of variance explained by factors


class AlphaOrthogonalizer:
    """Strip common factor exposure from alpha signals.

    Given a vector of alpha scores (one per ticker) and a matrix of
    factor betas (per ticker), performs cross-sectional regression:

        alpha_i = sum(beta_ik * lambda_k) + epsilon_i

    The residual epsilon_i is the pure, factor-neutral alpha.
    """

    def orthogonalize(
        self,
        raw_scores: dict[str, float],
        factor_betas: pd.DataFrame | None = None,
        factor_returns: pd.Series | None = None,
    ) -> OrthogonalizedAlpha:
        """Remove factor exposure from raw alpha scores.

        Args:
            raw_scores: Ticker -> raw alpha score (e.g. model probability).
            factor_betas: DataFrame with tickers as index and factors as
                columns (e.g. Mkt-RF, SMB, HML, RMW, CMA, Mom).
                If None, returns raw scores unchanged.
            factor_returns: Optional cumulative factor returns for the
                relevant period.  If provided, directly subtracts
                beta * factor_return from each ticker's alpha.

        Returns:
            OrthogonalizedAlpha with pure scores and diagnostics.
        """
        if factor_betas is None or factor_betas.empty:
            return OrthogonalizedAlpha(
                scores=raw_scores,
                factor_exposure_removed={},
                r_squared=0.0,
            )

        tickers = sorted(set(raw_scores.keys()) & set(factor_betas.index))
        if len(tickers) < 5:
            logger.warning(
                "Too few tickers for orthogonalization (%d), returning raw",
                len(tickers),
            )
            return OrthogonalizedAlpha(
                scores=raw_scores,
                factor_exposure_removed={},
                r_squared=0.0,
            )

        # Build alpha vector and beta matrix
        y = np.array([raw_scores[t] for t in tickers])
        X = factor_betas.loc[tickers].values
        factor_names = list(factor_betas.columns)

        if factor_returns is not None:
            # Direct subtraction: alpha_i = raw_i - sum(beta_ik * F_k)
            F = factor_returns.reindex(factor_names).fillna(0).values
            adjustment = X @ F
            residuals = y - adjustment

            factor_exposure = dict(zip(factor_names, F.tolist()))

            ss_total = float(np.var(y) * len(y))
            ss_resid = float(np.var(residuals) * len(residuals))
            r2 = 1.0 - ss_resid / ss_total if ss_total > 0 else 0.0
        else:
            # Cross-sectional regression: alpha = X*lambda + epsilon
            # OLS: lambda = (X'X)^-1 X'y
            try:
                XtX = X.T @ X
                Xty = X.T @ y
                lambdas = np.linalg.solve(XtX + 1e-6 * np.eye(len(factor_names)), Xty)
            except np.linalg.LinAlgError:
                return OrthogonalizedAlpha(
                    scores=raw_scores,
                    factor_exposure_removed={},
                    r_squared=0.0,
                )

            predicted = X @ lambdas
            residuals = y - predicted

            factor_exposure = dict(zip(factor_names, lambdas.tolist()))

            ss_total = float(np.sum((y - y.mean()) ** 2))
            ss_resid = float(np.sum(residuals**2))
            r2 = 1.0 - ss_resid / ss_total if ss_total > 0 else 0.0

        # Build result dict
        pure_scores = dict(zip(tickers, residuals.tolist()))

        # Add back tickers that weren't in factor_betas (keep raw score)
        for t, s in raw_scores.items():
            if t not in pure_scores:
                pure_scores[t] = s

        logger.info(
            "Orthogonalized %d alphas: R²=%.3f, factor exposure: %s",
            len(tickers),
            r2,
            {k: f"{v:.4f}" for k, v in factor_exposure.items()},
        )

        return OrthogonalizedAlpha(
            scores=pure_scores,
            factor_exposure_removed=factor_exposure,
            r_squared=round(r2, 4),
        )

    @staticmethod
    def combine_orthogonalized(
        alpha_sets: list[dict[str, float]],
        weights: list[float] | None = None,
    ) -> dict[str, float]:
        """Combine multiple orthogonalized alpha vectors.

        Uses inverse-variance weighting if weights not provided.

        Args:
            alpha_sets: List of ticker->score dicts (orthogonalized).
            weights: Optional weights for each alpha set.

        Returns:
            Combined ticker->score dict.
        """
        if not alpha_sets:
            return {}

        if weights is None:
            # Inverse-variance weighting
            weights = []
            for alphas in alpha_sets:
                vals = list(alphas.values())
                var = float(np.var(vals)) if vals else 1.0
                weights.append(1.0 / max(var, 1e-8))

        # Normalize weights
        total_w = sum(weights)
        if total_w <= 0:
            weights = [1.0 / len(alpha_sets)] * len(alpha_sets)
            total_w = 1.0
        norm_weights = [w / total_w for w in weights]

        # Weighted combination
        all_tickers: set[str] = set()
        for alphas in alpha_sets:
            all_tickers.update(alphas.keys())

        combined: dict[str, float] = {}
        for ticker in all_tickers:
            score = 0.0
            w_sum = 0.0
            for alphas, w in zip(alpha_sets, norm_weights):
                if ticker in alphas:
                    score += w * alphas[ticker]
                    w_sum += w
            combined[ticker] = score / w_sum if w_sum > 0 else 0.0

        return combined

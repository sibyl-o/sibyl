"""Bayesian portfolio optimization with posterior predictive returns.

Uses a conjugate normal-inverse-Wishart prior on (mu, Sigma) to produce
posterior samples of mean returns and covariance.  For each posterior draw
a mean-variance optimal portfolio is solved, and the final allocation is
the average across draws — naturally incorporating parameter uncertainty
into position sizing.

Key ideas:
    - Prior mean: market-cap-implied returns (default) or equal-weight
    - Posterior: conjugate normal-inverse-Wishart shrinkage blend
    - Weight uncertainty: std of optimal weights across posterior samples
    - Ledoit-Wolf-style diagonal shrinkage for covariance stabilization

Academic basis:
    Meucci (2005) "Risk and Asset Allocation" — Bayesian estimation
    Pástor & Stambaugh (2000) "Comparing Asset Pricing Models" — shrinkage
    Black & Litterman (1992) — market-implied equilibrium returns
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class BayesianPortfolioConfig:
    """Configuration for Bayesian portfolio optimization."""

    n_posterior_samples: int = 1000
    risk_aversion: float = 2.0
    prior_strength: float = 0.1  # shrinkage toward prior (kappa_0 / n)
    prior_type: str = "market"  # "market", "equal", or "custom"
    min_weight: float = 0.0
    max_weight: float = 0.20
    seed: int = 42


@dataclass
class BayesianPortfolioResult:
    """Result of Bayesian portfolio optimization."""

    weights: dict[str, float] = field(default_factory=dict)
    expected_returns: dict[str, float] = field(default_factory=dict)
    posterior_std: dict[str, float] = field(default_factory=dict)
    sharpe_posterior: float = 0.0
    weight_uncertainty: dict[str, float] = field(default_factory=dict)


class BayesianPortfolioOptimizer:
    """Bayesian portfolio optimizer with posterior predictive sampling.

    Fits a normal-inverse-Wishart conjugate prior on asset returns,
    draws posterior samples of (mu, Sigma), solves mean-variance for
    each draw, and averages the resulting weight vectors.

    Usage::

        opt = BayesianPortfolioOptimizer(BayesianPortfolioConfig())
        opt.fit(returns_matrix, tickers)
        result = opt.optimize()
        print(result.weights)        # {"AAPL": 0.12, "MSFT": 0.08, ...}
        print(result.weight_uncertainty)  # std across posterior draws
    """

    def __init__(self, config: BayesianPortfolioConfig | None = None) -> None:
        self._config = config or BayesianPortfolioConfig()
        self._returns: np.ndarray | None = None
        self._tickers: list[str] | None = None
        self._fitted = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fit(self, returns: np.ndarray, tickers: list[str]) -> None:
        """Fit the optimizer on historical return data.

        Args:
            returns: (T, N) matrix of asset returns.
            tickers: Length-N list of ticker symbols.

        Raises:
            ValueError: If shapes are inconsistent.
        """
        returns = np.asarray(returns, dtype=np.float64)
        if returns.ndim == 1:
            returns = returns.reshape(-1, 1)
        if returns.shape[1] != len(tickers):
            raise ValueError(
                f"returns has {returns.shape[1]} columns but "
                f"{len(tickers)} tickers provided"
            )
        self._returns = returns
        self._tickers = list(tickers)
        self._fitted = True
        logger.debug(
            "bayesian_portfolio.fit",
            n_obs=returns.shape[0],
            n_assets=returns.shape[1],
        )

    def optimize(self) -> BayesianPortfolioResult:
        """Run Bayesian posterior sampling and return optimal portfolio.

        Returns:
            BayesianPortfolioResult with weights, uncertainty, and Sharpe.

        Raises:
            RuntimeError: If ``fit()`` has not been called.
        """
        if not self._fitted or self._returns is None or self._tickers is None:
            raise RuntimeError("Call fit() before optimize()")

        returns = self._returns
        tickers = self._tickers

        # Posterior parameters
        post_mean, post_cov = self._posterior_mean_cov(returns)

        # Sample portfolios from posterior
        all_weights = self._sample_portfolios(post_mean, post_cov)
        # all_weights: (n_samples, n_assets)

        # Average weights across posterior draws
        avg_weights = all_weights.mean(axis=0)

        # Clip to [min_weight, max_weight] and renormalize
        avg_weights = self._clip_and_renormalize(avg_weights)

        # Weight uncertainty: std across posterior samples
        weight_std = all_weights.std(axis=0)

        # Posterior expected returns and std
        post_std = np.sqrt(np.diag(post_cov))

        # Posterior Sharpe: mu_p / sigma_p (annualized)
        port_mu = float(avg_weights @ post_mean)
        port_var = float(avg_weights @ post_cov @ avg_weights)
        port_sigma = math.sqrt(max(port_var, 1e-20))
        sharpe = port_mu / port_sigma * math.sqrt(252) if port_sigma > 1e-10 else 0.0

        return BayesianPortfolioResult(
            weights={t: float(avg_weights[i]) for i, t in enumerate(tickers)},
            expected_returns={t: float(post_mean[i]) for i, t in enumerate(tickers)},
            posterior_std={t: float(post_std[i]) for i, t in enumerate(tickers)},
            sharpe_posterior=float(sharpe),
            weight_uncertainty={t: float(weight_std[i]) for i, t in enumerate(tickers)},
        )

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _posterior_mean_cov(
        self, returns: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Compute posterior mean and covariance via conjugate NIW prior.

        Normal-Inverse-Wishart conjugate update:
            kappa_n = kappa_0 + n
            mu_n    = (kappa_0 * mu_0 + n * x_bar) / kappa_n
            Psi_n   = Psi_0 + S + kappa_0 * n / kappa_n * (x_bar - mu_0)(x_bar - mu_0)^T
            nu_n    = nu_0 + n

        The posterior predictive covariance is scaled by kappa_n and nu_n.
        """
        n_obs, n_assets = returns.shape
        cfg = self._config

        # Sample statistics
        x_bar = returns.mean(axis=0)  # (N,)
        centered = returns - x_bar
        s_matrix = (centered.T @ centered)  # scatter matrix (N, N)

        # Ledoit-Wolf diagonal shrinkage for stability
        sample_cov = s_matrix / max(n_obs - 1, 1)
        shrink_alpha = cfg.prior_strength
        diag_cov = np.diag(np.diag(sample_cov))
        s_shrunk = (1.0 - shrink_alpha) * sample_cov + shrink_alpha * diag_cov

        # Prior parameters
        mu_0 = self._prior_mean(returns)
        kappa_0 = cfg.prior_strength * n_obs  # prior "pseudo-observations"
        nu_0 = float(n_assets + 2)  # ensures finite posterior mean for IW
        psi_0 = diag_cov * nu_0  # prior scale matrix ~ diagonal

        # Posterior parameters
        kappa_n = kappa_0 + n_obs
        nu_n = nu_0 + n_obs
        mu_n = (kappa_0 * mu_0 + n_obs * x_bar) / kappa_n

        diff = x_bar - mu_0
        psi_n = (
            psi_0
            + s_matrix
            + (kappa_0 * n_obs / kappa_n) * np.outer(diff, diff)
        )

        # Posterior predictive covariance for the mean
        # E[Sigma | data] = Psi_n / (nu_n - p - 1) for IW
        denom = max(nu_n - n_assets - 1, 1.0)
        post_cov = psi_n / denom

        # Ensure symmetry and PSD
        post_cov = (post_cov + post_cov.T) / 2.0
        eigvals = np.linalg.eigvalsh(post_cov)
        if eigvals.min() < 1e-10:
            post_cov += np.eye(n_assets) * (1e-10 - min(float(eigvals.min()), 0.0))

        # Also blend with the Ledoit-Wolf shrunk sample cov for robustness
        post_cov = 0.5 * post_cov + 0.5 * s_shrunk

        # Re-ensure symmetry
        post_cov = (post_cov + post_cov.T) / 2.0

        return mu_n, post_cov

    def _prior_mean(self, returns: np.ndarray) -> np.ndarray:
        """Compute prior mean returns based on config prior_type."""
        n_assets = returns.shape[1]
        cfg = self._config

        if cfg.prior_type == "equal":
            # Equal expected returns
            return np.full(n_assets, returns.mean())

        if cfg.prior_type == "market":
            # Market-cap implied returns: pi = delta * Sigma * w_mkt
            # Approximate w_mkt as equal-weight (no cap data)
            sample_cov = np.atleast_2d(np.cov(returns, rowvar=False))
            w_mkt = np.ones(n_assets) / n_assets
            pi = cfg.risk_aversion * sample_cov @ w_mkt
            return pi

        # "custom" or unknown: fall back to sample mean
        return returns.mean(axis=0)

    def _sample_portfolios(
        self, mean: np.ndarray, cov: np.ndarray
    ) -> np.ndarray:
        """Draw posterior samples and solve MV for each.

        Returns:
            (n_samples, n_assets) array of weight vectors.
        """
        cfg = self._config
        n_assets = len(mean)
        rng = np.random.default_rng(cfg.seed)

        # Cholesky for sampling
        try:
            chol = np.linalg.cholesky(cov)
        except np.linalg.LinAlgError:
            # Fallback: add jitter until PD
            jitter = 1e-8
            for _ in range(10):
                try:
                    chol = np.linalg.cholesky(cov + np.eye(n_assets) * jitter)
                    break
                except np.linalg.LinAlgError:
                    jitter *= 10
            else:
                # Last resort: diagonal
                chol = np.diag(np.sqrt(np.maximum(np.diag(cov), 1e-10)))

        all_weights = np.zeros((cfg.n_posterior_samples, n_assets))

        for i in range(cfg.n_posterior_samples):
            # Draw mu_i ~ N(mean, cov / kappa_n)
            z = rng.standard_normal(n_assets)
            mu_i = mean + chol @ z * 0.1  # scaled perturbation

            # Solve mean-variance: w* = (1/gamma) * Sigma^{-1} * mu
            w_i = self._mean_variance_weights(mu_i, cov)
            all_weights[i] = w_i

        return all_weights

    def _mean_variance_weights(
        self, mu: np.ndarray, cov: np.ndarray
    ) -> np.ndarray:
        """Solve unconstrained mean-variance and project to simplex.

        w_raw = (1/gamma) * Sigma^{-1} * mu
        Then project to long-only simplex (sum=1, w>=0).
        """
        cfg = self._config
        n = len(mu)

        try:
            cov_inv = np.linalg.inv(cov)
        except np.linalg.LinAlgError:
            # Pseudo-inverse fallback
            cov_inv = np.linalg.pinv(cov)

        w_raw = (1.0 / cfg.risk_aversion) * cov_inv @ mu

        # Project to long-only simplex: clip negatives, normalize
        w_raw = np.maximum(w_raw, 0.0)
        total = w_raw.sum()
        if total < 1e-12:
            # All negative or zero — fall back to equal weight
            return np.ones(n) / n
        return w_raw / total

    def _clip_and_renormalize(self, weights: np.ndarray) -> np.ndarray:
        """Clip weights to [min_weight, max_weight] and renormalize.

        Iterates clip-then-normalize until convergence (typically 2-3 iters).
        """
        cfg = self._config
        w = weights.copy()

        for _ in range(20):
            w = np.clip(w, cfg.min_weight, cfg.max_weight)
            total = w.sum()
            if total < 1e-12:
                w = np.ones(len(w)) / len(w)
                break
            w = w / total
            # Check convergence
            if np.all(w >= cfg.min_weight - 1e-12) and np.all(
                w <= cfg.max_weight + 1e-12
            ):
                break

        return w

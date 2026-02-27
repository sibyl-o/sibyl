"""Monte Carlo correlation shock stress testing.

Fits a Gaussian copula to cross-domain P&L returns, then generates
stress scenarios under an elevated correlation regime.  The resulting
VaR/CVaR is used to dynamically scale position limits.

Usage::

    tester = CorrelationShockTester(CorrelationShockConfig())
    tester.fit(pnl_matrix)              # (T, N_domains) daily returns
    result = tester.generate_shock_scenarios()
    intensity = tester.stress_intensity()
    limit_mult = tester.limit_multiplier()   # 1.0 / 0.5 / 0.2

Reference:
    Embrechts, McNeil & Straumann (2002). "Correlation and Dependence in
    Risk Management: Properties and Pitfalls."
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import StrEnum

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


class StressIntensity(StrEnum):
    """Qualitative stress classification."""

    NORMAL = "normal"
    ELEVATED = "elevated"
    EXTREME = "extreme"


@dataclass(frozen=True)
class ShockResult:
    """Output from a correlation shock simulation.

    Attributes:
        var_pct: Value-at-Risk (95th percentile) as a fraction of portfolio.
        cvar_pct: Conditional VaR (expected shortfall beyond VaR) as fraction.
        max_loss_pct: Worst simulated loss as fraction.
        intensity: Qualitative classification.
        n_simulations: Number of Monte Carlo samples.
        shocked_corr_mean: Mean off-diagonal correlation in the shocked matrix.
    """

    var_pct: float
    cvar_pct: float
    max_loss_pct: float
    intensity: StressIntensity
    n_simulations: int
    shocked_corr_mean: float


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class CorrelationShockConfig:
    """Configuration for correlation shock stress testing.

    Attributes:
        n_sims: Number of Monte Carlo simulations per shock test.
        shock_multiplier: Factor to elevate correlation (corr * mult, clamped to 1).
        refit_interval_trades: Re-fit every N trades (caller must track).
        elevated_var_threshold: VaR above this → ELEVATED.
        extreme_var_threshold: VaR above this → EXTREME.
        confidence_level: VaR/CVaR confidence (e.g. 0.95).
        min_observations: Minimum return observations before fitting.
        elevated_limit_mult: Position limit multiplier when ELEVATED.
        extreme_limit_mult: Position limit multiplier when EXTREME.
    """

    n_sims: int = 10_000
    shock_multiplier: float = 2.0
    refit_interval_trades: int = 500
    elevated_var_threshold: float = 0.05
    extreme_var_threshold: float = 0.10
    confidence_level: float = 0.95
    min_observations: int = 20
    elevated_limit_mult: float = 0.5
    extreme_limit_mult: float = 0.2

    def __post_init__(self) -> None:
        if self.n_sims < 100:
            raise ValueError(f"n_sims must be >= 100, got {self.n_sims}")
        if self.shock_multiplier < 1.0:
            raise ValueError(
                f"shock_multiplier must be >= 1.0, got {self.shock_multiplier}"
            )
        if not (0 < self.confidence_level < 1):
            raise ValueError(
                f"confidence_level must be in (0, 1), got {self.confidence_level}"
            )
        if self.elevated_var_threshold >= self.extreme_var_threshold:
            raise ValueError(
                "elevated_var_threshold must be < extreme_var_threshold"
            )
        if self.min_observations < 2:
            raise ValueError(
                f"min_observations must be >= 2, got {self.min_observations}"
            )


# ---------------------------------------------------------------------------
# Core tester
# ---------------------------------------------------------------------------


class CorrelationShockTester:
    """Monte Carlo copula-based correlation shock stress tester.

    Workflow:
        1. ``fit(pnl_matrix)`` — estimate per-domain mean/std and correlation.
        2. ``generate_shock_scenarios()`` — simulate under elevated correlation.
        3. ``stress_intensity()`` / ``limit_multiplier()`` — query cached result.
    """

    def __init__(self, config: CorrelationShockConfig | None = None) -> None:
        self._config = config or CorrelationShockConfig()
        self._means: np.ndarray | None = None
        self._stds: np.ndarray | None = None
        self._corr: np.ndarray | None = None
        self._n_domains: int = 0
        self._fitted: bool = False
        self._last_result: ShockResult | None = None
        self._rng = np.random.default_rng(42)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def fit(self, pnl_matrix: np.ndarray) -> None:
        """Fit marginal distributions and correlation matrix.

        Args:
            pnl_matrix: (T, N_domains) array of daily return observations.
                        Each column is a domain's return series.
        """
        if pnl_matrix.ndim != 2:
            raise ValueError(f"Expected 2-D array, got shape {pnl_matrix.shape}")

        n_obs, n_domains = pnl_matrix.shape
        if n_obs < self._config.min_observations:
            logger.debug(
                "Insufficient observations for shock test (%d < %d)",
                n_obs,
                self._config.min_observations,
            )
            self._fitted = False
            return

        if n_domains < 2:
            logger.debug("Need at least 2 domains for correlation stress")
            self._fitted = False
            return

        self._means = np.nanmean(pnl_matrix, axis=0)
        self._stds = np.nanstd(pnl_matrix, axis=0)

        # Guard against zero-variance domains
        self._stds = np.maximum(self._stds, 1e-10)

        # Correlation matrix (handle NaN rows gracefully)
        valid_mask = ~np.any(np.isnan(pnl_matrix), axis=1)
        valid_data = pnl_matrix[valid_mask]
        if len(valid_data) < self._config.min_observations:
            self._fitted = False
            return

        self._corr = np.corrcoef(valid_data, rowvar=False)
        # Ensure positive semi-definite (numerical robustness)
        self._corr = self._nearest_psd(self._corr)
        self._n_domains = n_domains
        self._fitted = True
        self._last_result = None  # Invalidate cached result

    def generate_shock_scenarios(
        self,
        n_sims: int | None = None,
        shock_multiplier: float | None = None,
    ) -> ShockResult:
        """Simulate portfolio losses under elevated correlation.

        Args:
            n_sims: Override number of simulations (default: config).
            shock_multiplier: Override shock multiplier (default: config).

        Returns:
            ShockResult with VaR, CVaR, and classification.
        """
        if not self._fitted or self._corr is None:
            return ShockResult(
                var_pct=0.0,
                cvar_pct=0.0,
                max_loss_pct=0.0,
                intensity=StressIntensity.NORMAL,
                n_simulations=0,
                shocked_corr_mean=0.0,
            )

        n = n_sims or self._config.n_sims
        mult = shock_multiplier or self._config.shock_multiplier

        # Shock the correlation matrix: off-diagonal *= multiplier, clamped to [-1, 1]
        shocked_corr = self._shock_correlation(self._corr, mult)

        # Mean off-diagonal correlation for diagnostics
        n_dom = self._n_domains
        if n_dom > 1:
            mask = ~np.eye(n_dom, dtype=bool)
            shocked_mean_corr = float(np.mean(shocked_corr[mask]))
        else:
            shocked_mean_corr = 0.0

        # Cholesky decomposition for sampling
        try:
            L = np.linalg.cholesky(shocked_corr)
        except np.linalg.LinAlgError:
            # If shocked matrix isn't PD, fall back to nearest PSD
            shocked_corr = self._nearest_psd(shocked_corr)
            L = np.linalg.cholesky(shocked_corr)

        # Generate correlated standard normals
        z = self._rng.standard_normal((n, n_dom))
        correlated = z @ L.T

        # Transform to return space: r = μ + σ * z_correlated
        assert self._means is not None and self._stds is not None
        returns = self._means + self._stds * correlated

        # Portfolio returns = equal-weighted sum across domains
        portfolio_returns = np.mean(returns, axis=1)

        # Losses (negative returns)
        losses = -portfolio_returns

        # VaR and CVaR
        var_quantile = np.percentile(losses, self._config.confidence_level * 100)
        tail_losses = losses[losses >= var_quantile]
        cvar = float(np.mean(tail_losses)) if len(tail_losses) > 0 else float(var_quantile)

        var_pct = max(float(var_quantile), 0.0)
        cvar_pct = max(cvar, 0.0)
        max_loss = max(float(np.max(losses)), 0.0)

        intensity = self._classify(var_pct)

        result = ShockResult(
            var_pct=var_pct,
            cvar_pct=cvar_pct,
            max_loss_pct=max_loss,
            intensity=intensity,
            n_simulations=n,
            shocked_corr_mean=shocked_mean_corr,
        )
        self._last_result = result
        return result

    def stress_intensity(self) -> StressIntensity:
        """Return the intensity from the last shock test.

        Runs generate_shock_scenarios() if not already cached.
        """
        if self._last_result is None:
            self.generate_shock_scenarios()
        return self._last_result.intensity if self._last_result else StressIntensity.NORMAL

    def limit_multiplier(self) -> float:
        """Return the position limit multiplier based on stress intensity.

        Returns:
            1.0 for NORMAL, elevated_limit_mult for ELEVATED,
            extreme_limit_mult for EXTREME.
        """
        intensity = self.stress_intensity()
        if intensity == StressIntensity.EXTREME:
            return self._config.extreme_limit_mult
        if intensity == StressIntensity.ELEVATED:
            return self._config.elevated_limit_mult
        return 1.0

    def reset(self) -> None:
        """Clear all fitted state."""
        self._means = None
        self._stds = None
        self._corr = None
        self._fitted = False
        self._last_result = None
        self._n_domains = 0

    @property
    def config(self) -> CorrelationShockConfig:
        """Current configuration."""
        return self._config

    @property
    def fitted(self) -> bool:
        """Whether the tester has been fitted."""
        return self._fitted

    @property
    def last_result(self) -> ShockResult | None:
        """Last shock test result (None if not yet run)."""
        return self._last_result

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _shock_correlation(corr: np.ndarray, multiplier: float) -> np.ndarray:
        """Elevate off-diagonal correlations by multiplier, clamp to [-1, 1].

        Preserves diagonal (identity) and ensures the matrix remains symmetric.
        """
        shocked = corr.copy()
        n = corr.shape[0]
        for i in range(n):
            for j in range(i + 1, n):
                new_val = np.clip(corr[i, j] * multiplier, -1.0, 1.0)
                shocked[i, j] = new_val
                shocked[j, i] = new_val
        return shocked

    @staticmethod
    def _nearest_psd(matrix: np.ndarray) -> np.ndarray:
        """Project a symmetric matrix to nearest positive semi-definite.

        Uses eigenvalue clipping: replace negative eigenvalues with a small
        positive value, then reconstruct.
        """
        eigvals, eigvecs = np.linalg.eigh(matrix)
        eigvals = np.maximum(eigvals, 1e-10)
        result = eigvecs @ np.diag(eigvals) @ eigvecs.T
        # Re-symmetrize (numerical safety)
        result = (result + result.T) / 2.0
        # Enforce unit diagonal for correlation matrix
        d = np.sqrt(np.diag(result))
        d = np.maximum(d, 1e-10)
        result = result / np.outer(d, d)
        np.fill_diagonal(result, 1.0)
        return result  # type: ignore[no-any-return]

    def _classify(self, var_pct: float) -> StressIntensity:
        """Classify stress intensity based on VaR."""
        if var_pct >= self._config.extreme_var_threshold:
            return StressIntensity.EXTREME
        if var_pct >= self._config.elevated_var_threshold:
            return StressIntensity.ELEVATED
        return StressIntensity.NORMAL

"""
EVT-based tail risk estimation using Generalized Pareto Distribution.

Fits GPD to daily P&L losses exceeding a threshold (Peaks Over Threshold).
Provides CVaR (Expected Shortfall) at configurable confidence levels.
Used as a risk gate to scale position sizes when portfolio tail risk is elevated.

Reference: McNeil & Frey (2000), "Estimation of tail-related risk measures
for heteroscedastic financial time series."

Two classes:
    TailRiskEstimator -- fits GPD and computes VaR/CVaR from daily returns.
    CVaRGate          -- risk gate that scales/blocks signals based on CVaR.

Usage:
    from sibyl.risk.tail_risk import CVaRGate, TailRiskConfig

    gate = CVaRGate(TailRiskConfig(cvar_confidence=0.95))
    gate.update(daily_returns)
    result = gate.check(signal)
    if not result.approved:
        logger.warning("Blocked by tail risk: %s", result.reason)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from scipy.stats import genpareto

from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)


@dataclass
class TailRiskConfig:
    """Configuration for EVT tail risk estimation."""

    cvar_confidence: float = 0.95  # Confidence level for CVaR
    threshold_quantile: float = 0.90  # POT threshold (top 10% of losses)
    min_observations: int = 30  # Minimum daily returns before fitting
    elevated_cvar_cents: int = 5000  # CVaR above this -> scale to 0.5x
    extreme_cvar_cents: int = 10000  # CVaR above this -> block
    equity_cents: int = 100_000  # Portfolio size for CVaR cents conversion
    window_days: int = 60  # Rolling window for GPD fitting

    def __post_init__(self) -> None:
        if not (0 < self.cvar_confidence < 1):
            raise ValueError(f"cvar_confidence must be in (0, 1), got {self.cvar_confidence}")
        if not (0 < self.threshold_quantile < 1):
            raise ValueError(f"threshold_quantile must be in (0, 1), got {self.threshold_quantile}")
        if self.min_observations < 1:
            raise ValueError(f"min_observations must be >= 1, got {self.min_observations}")
        if self.elevated_cvar_cents >= self.extreme_cvar_cents:
            raise ValueError(
                f"elevated_cvar_cents ({self.elevated_cvar_cents}) must be < "
                f"extreme_cvar_cents ({self.extreme_cvar_cents})"
            )
        if self.equity_cents <= 0:
            raise ValueError(f"equity_cents must be > 0, got {self.equity_cents}")
        if self.window_days < 1:
            raise ValueError(f"window_days must be >= 1, got {self.window_days}")


@dataclass
class CVaRCheckResult:
    """Result from CVaR gate check."""

    approved: bool
    scale: float = 1.0
    reason: str = ""
    cvar_cents: int = 0
    is_elevated: bool = False
    is_extreme: bool = False


class TailRiskEstimator:
    """Fits GPD to daily P&L losses and computes VaR/CVaR.

    Uses the Peaks Over Threshold (POT) method:
    1. Convert returns to losses (negate negative returns).
    2. Set threshold at ``threshold_quantile`` of losses.
    3. Fit GPD to exceedances above threshold via MLE.
    4. Compute VaR and CVaR from fitted GPD parameters.
    """

    def __init__(self, config: TailRiskConfig | None = None) -> None:
        self.config = config or TailRiskConfig()
        self._fitted = False
        self._c: float = 0.0  # GPD shape parameter
        self._sigma: float = 0.0  # GPD scale parameter
        self._u: float = 0.0  # POT threshold
        self._n_exceed: int = 0  # Number of exceedances
        self._n_total: int = 0  # Total observations

    @property
    def fitted(self) -> bool:
        """Whether GPD has been fitted to sufficient data."""
        return self._fitted

    def fit(self, daily_returns: list[float]) -> None:
        """Fit GPD to losses exceeding the POT threshold.

        Args:
            daily_returns: List of daily return fractions (e.g. -0.02 = -2%).
                Only negative returns contribute losses.
        """
        # Convert to losses (positive values)
        losses = [-r for r in daily_returns if r < 0]

        if len(losses) < self.config.min_observations:
            self._fitted = False
            logger.debug(
                "TailRiskEstimator: insufficient losses (%d < %d), skipping fit",
                len(losses),
                self.config.min_observations,
            )
            return

        # Sort losses and compute threshold
        losses_sorted = sorted(losses)
        threshold_idx = int(len(losses_sorted) * self.config.threshold_quantile)
        # Clamp to valid range
        threshold_idx = min(threshold_idx, len(losses_sorted) - 2)
        self._u = losses_sorted[threshold_idx]

        # Exceedances above threshold
        exceedances = [loss - self._u for loss in losses_sorted if loss > self._u]

        if len(exceedances) < 3:
            self._fitted = False
            logger.debug(
                "TailRiskEstimator: insufficient exceedances (%d), skipping fit",
                len(exceedances),
            )
            return

        # MLE fit with location fixed at 0 (standard for POT)
        try:
            c, _loc, sigma = genpareto.fit(exceedances, floc=0)
        except Exception:
            self._fitted = False
            logger.warning("GPD fit failed", exc_info=True)
            return

        self._c = c
        self._sigma = sigma
        self._n_exceed = len(exceedances)
        self._n_total = len(losses)
        self._fitted = True

        if self._c >= 1.0:
            logger.warning(
                "GPD shape parameter >= 1.0 (%.4f): distribution has infinite mean. "
                "CVaR will be undefined. Consider increasing min_observations or "
                "checking for data quality issues.",
                self._c,
            )

        logger.debug(
            "GPD fit: shape=%.4f, scale=%.4f, threshold=%.6f, "
            "exceedances=%d/%d",
            self._c,
            self._sigma,
            self._u,
            self._n_exceed,
            self._n_total,
        )

    def var(self, confidence: float = 0.95) -> float:
        """Value at Risk at the given confidence level (in return units).

        Args:
            confidence: Confidence level (e.g. 0.95 for 95% VaR).

        Returns:
            VaR as a positive fraction of portfolio (e.g. 0.05 = 5% loss).

        Raises:
            RuntimeError: If estimator has not been fitted.
        """
        if not self._fitted:
            raise RuntimeError("TailRiskEstimator not fitted")

        tail_prob = self._n_total / self._n_exceed * (1.0 - confidence)

        if abs(self._c) < 1e-10:
            # Exponential tail (shape ~ 0)
            return self._u + self._sigma * math.log(max(tail_prob, 1e-15))
        else:
            return float(self._u + (self._sigma / self._c) * (
                tail_prob ** (-self._c) - 1.0
            ))

    def cvar(self, confidence: float = 0.95) -> float:
        """Conditional Value at Risk (Expected Shortfall) in return units.

        CVaR = E[Loss | Loss > VaR]. Always >= VaR by definition.

        Args:
            confidence: Confidence level.

        Returns:
            CVaR as a positive fraction of portfolio.

        Raises:
            RuntimeError: If estimator has not been fitted.
            ValueError: If shape parameter >= 1 (infinite mean).
        """
        if not self._fitted:
            raise RuntimeError("TailRiskEstimator not fitted")

        if self._c >= 1.0:
            raise ValueError(
                f"CVaR undefined for GPD shape >= 1 (got {self._c:.4f}). "
                "Distribution has infinite mean."
            )

        var_val = self.var(confidence)
        return var_val / (1.0 - self._c) + (self._sigma - self._c * self._u) / (
            1.0 - self._c
        )

    def cvar_cents(
        self, confidence: float = 0.95, equity_cents: int = 100_000
    ) -> int:
        """CVaR converted to cents given portfolio equity.

        Args:
            confidence: Confidence level.
            equity_cents: Portfolio value in cents.

        Returns:
            CVaR in cents (always non-negative).
        """
        return max(0, round(self.cvar(confidence) * equity_cents))

    def is_elevated(self, threshold_cents: int = 5000) -> bool:
        """True if CVaR exceeds the elevated threshold."""
        if not self._fitted:
            return False
        cents = self.cvar_cents(self.config.cvar_confidence, self.config.equity_cents)
        return cents > threshold_cents

    def is_extreme(self, threshold_cents: int = 10000) -> bool:
        """True if CVaR exceeds the extreme threshold."""
        if not self._fitted:
            return False
        cents = self.cvar_cents(self.config.cvar_confidence, self.config.equity_cents)
        return cents > threshold_cents

    def summary(self) -> dict:
        """Return a summary of the fitted GPD and risk metrics."""
        if not self._fitted:
            return {"fitted": False}

        try:
            var95 = self.var(0.95)
            cvar95 = self.cvar(0.95)
            cvar99 = self.cvar(0.99)
        except (RuntimeError, ValueError):
            var95 = cvar95 = cvar99 = float("nan")

        return {
            "fitted": True,
            "shape": round(self._c, 6),
            "scale": round(self._sigma, 6),
            "threshold": round(self._u, 6),
            "n_exceedances": self._n_exceed,
            "n_total": self._n_total,
            "var_95": round(var95, 6),
            "cvar_95": round(cvar95, 6),
            "cvar_99": round(cvar99, 6),
        }


class CVaRGate:
    """Risk gate that scales/blocks signals based on CVaR tail risk.

    Fits GPD to daily returns from DrawdownMonitor and gates signals:
    - Normal: pass through (scale=1.0)
    - Elevated: scale to 0.5x (CVaR above elevated_cvar_cents)
    - Extreme: block (CVaR above extreme_cvar_cents)

    Call ``update(daily_returns)`` daily before checking signals.
    """

    def __init__(self, config: TailRiskConfig | None = None) -> None:
        self.config = config or TailRiskConfig()
        self._estimator = TailRiskEstimator(self.config)

    @property
    def estimator(self) -> TailRiskEstimator:
        """Direct access to the underlying estimator."""
        return self._estimator

    def update(self, daily_returns: list[float]) -> None:
        """Refit GPD with latest daily returns. Call daily."""
        # Trim to rolling window
        window = daily_returns[-self.config.window_days :]
        self._estimator.fit(window)

    def check(self, signal: Signal) -> CVaRCheckResult:
        """Check if signal should be scaled/blocked due to tail risk.

        Args:
            signal: The trade signal to evaluate.

        Returns:
            CVaRCheckResult with approval status and scaling.
        """
        if not self._estimator.fitted:
            return CVaRCheckResult(approved=True, scale=1.0, reason="cold_start")

        try:
            cvar_cents = self._estimator.cvar_cents(
                self.config.cvar_confidence, self.config.equity_cents,
            )
        except ValueError:
            # shape >= 1.0 → infinite mean → extreme tail risk, block
            logger.warning("CVaR undefined (shape >= 1.0), blocking signal")
            return CVaRCheckResult(
                approved=False, scale=0.0,
                reason="infinite_mean_tail_risk (GPD shape >= 1.0)",
                is_extreme=True,
            )
        except RuntimeError:
            # Not fitted — pass through (cold start)
            return CVaRCheckResult(approved=True, scale=1.0, reason="cvar_not_fitted")

        if cvar_cents >= self.config.extreme_cvar_cents:
            return CVaRCheckResult(
                approved=False,
                scale=0.0,
                reason=(
                    f"extreme_tail_risk: CVaR={cvar_cents} >= "
                    f"{self.config.extreme_cvar_cents}"
                ),
                cvar_cents=cvar_cents,
                is_extreme=True,
            )

        if cvar_cents >= self.config.elevated_cvar_cents:
            return CVaRCheckResult(
                approved=True,
                scale=0.5,
                reason=(
                    f"elevated_tail_risk: CVaR={cvar_cents} >= "
                    f"{self.config.elevated_cvar_cents}"
                ),
                cvar_cents=cvar_cents,
                is_elevated=True,
            )

        return CVaRCheckResult(
            approved=True,
            scale=1.0,
            cvar_cents=cvar_cents,
        )

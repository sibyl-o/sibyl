"""Cross-domain tail dependence monitoring via empirical copula.

Computes upper and lower tail dependence coefficients (λ_U, λ_L) from
cross-domain return pairs to detect contagion risk — the probability that
extreme losses in one domain coincide with extreme losses in another.

Two approaches:
    - Empirical copula: λ_U ≈ P(X > VaR_X | Y > VaR_Y) at a rolling quantile.
    - Clayton copula (parametric): θ → λ_L = 2^{-1/θ} for lower-tail dependence.

Usage::

    monitor = TailDependenceMonitor(TailDependenceConfig(window_size=250))
    for rx, ry in zip(returns_x, returns_y):
        monitor.update(rx, ry)
    result = monitor.tail_dependence()
    if monitor.contagion_alert():
        logger.warning("Tail contagion: λ_U=%.3f", result.lambda_upper)

Reference:
    Joe, H. (1997). *Multivariate Models and Dependence Concepts.* Ch. 2.
    Embrechts, McNeil & Straumann (2002). "Correlation and Dependence in
    Risk Management: Properties and Pitfalls."
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass
from enum import StrEnum

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


class ContagionLevel(StrEnum):
    """Qualitative contagion classification."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass(frozen=True)
class TailDependenceResult:
    """Snapshot of tail dependence state.

    Attributes:
        lambda_upper: Upper tail dependence coefficient ∈ [0, 1].
        lambda_lower: Lower tail dependence coefficient ∈ [0, 1].
        contagion_level: Qualitative classification.
        n_observations: Number of return pairs in the window.
        clayton_theta: Fitted Clayton parameter (None if fit failed).
    """

    lambda_upper: float
    lambda_lower: float
    contagion_level: ContagionLevel
    n_observations: int
    clayton_theta: float | None = None


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass
class TailDependenceConfig:
    """Configuration for tail dependence monitoring.

    Attributes:
        quantile_threshold: VaR quantile for tail event definition (e.g. 0.95).
        window_size: Rolling window of return pairs.
        alert_threshold: λ_U above this triggers a contagion alert.
        medium_threshold: λ_U above this → MEDIUM (below alert → still MEDIUM).
        use_clayton: If True, also fit Clayton copula for parametric λ_L.
        min_observations: Minimum pairs before computing dependence.
    """

    quantile_threshold: float = 0.95
    window_size: int = 250
    alert_threshold: float = 0.6
    medium_threshold: float = 0.3
    use_clayton: bool = True
    min_observations: int = 30

    def __post_init__(self) -> None:
        if not (0.5 < self.quantile_threshold < 1.0):
            raise ValueError(
                f"quantile_threshold must be in (0.5, 1.0), got {self.quantile_threshold}"
            )
        if self.window_size < 10:
            raise ValueError(f"window_size must be >= 10, got {self.window_size}")
        if not (0.0 < self.alert_threshold <= 1.0):
            raise ValueError(
                f"alert_threshold must be in (0.0, 1.0], got {self.alert_threshold}"
            )
        if self.min_observations < 2:
            raise ValueError(
                f"min_observations must be >= 2, got {self.min_observations}"
            )


# ---------------------------------------------------------------------------
# Core monitor
# ---------------------------------------------------------------------------


class TailDependenceMonitor:
    """Rolling cross-domain tail dependence tracker.

    Maintains a deque of (return_x, return_y) pairs and computes empirical
    copula tail dependence coefficients on demand.

    The monitor is domain-agnostic — the caller decides which two return
    series to feed (e.g. crypto vs NFL daily returns).
    """

    def __init__(self, config: TailDependenceConfig | None = None) -> None:
        self._config = config or TailDependenceConfig()
        self._returns_x: deque[float] = deque(maxlen=self._config.window_size)
        self._returns_y: deque[float] = deque(maxlen=self._config.window_size)
        self._last_result: TailDependenceResult | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def update(self, return_x: float, return_y: float) -> None:
        """Add a cross-domain return pair.

        Args:
            return_x: Return from domain X (e.g. daily P&L %).
            return_y: Return from domain Y.
        """
        if math.isnan(return_x) or math.isnan(return_y):
            return
        self._returns_x.append(return_x)
        self._returns_y.append(return_y)
        # Invalidate cached result
        self._last_result = None

    def tail_dependence(self) -> TailDependenceResult:
        """Compute current tail dependence coefficients.

        Returns a cached result if no new data since last call.
        """
        if self._last_result is not None:
            return self._last_result

        n = len(self._returns_x)
        if n < self._config.min_observations:
            result = TailDependenceResult(
                lambda_upper=0.0,
                lambda_lower=0.0,
                contagion_level=ContagionLevel.LOW,
                n_observations=n,
            )
            self._last_result = result
            return result

        rx = np.array(self._returns_x)
        ry = np.array(self._returns_y)

        lambda_u = self._empirical_upper_tail(rx, ry)
        lambda_l = self._empirical_lower_tail(rx, ry)

        # Optional Clayton fit for parametric lower tail
        clayton_theta: float | None = None
        if self._config.use_clayton:
            clayton_theta = self._fit_clayton(rx, ry)
            if clayton_theta is not None and clayton_theta > 0:
                # Parametric λ_L = 2^{-1/θ}
                lambda_l_param = 2.0 ** (-1.0 / clayton_theta)
                # Average empirical and parametric for robustness
                lambda_l = 0.5 * (lambda_l + lambda_l_param)

        level = self._classify(lambda_u)

        result = TailDependenceResult(
            lambda_upper=lambda_u,
            lambda_lower=lambda_l,
            contagion_level=level,
            n_observations=n,
            clayton_theta=clayton_theta,
        )
        self._last_result = result
        return result

    def contagion_alert(self) -> bool:
        """Return True if upper tail dependence exceeds the alert threshold."""
        result = self.tail_dependence()
        return result.lambda_upper > self._config.alert_threshold

    def reset(self) -> None:
        """Clear all internal state."""
        self._returns_x.clear()
        self._returns_y.clear()
        self._last_result = None

    @property
    def config(self) -> TailDependenceConfig:
        """Current configuration."""
        return self._config

    @property
    def n_observations(self) -> int:
        """Number of return pairs in the window."""
        return len(self._returns_x)

    # ------------------------------------------------------------------
    # Empirical copula
    # ------------------------------------------------------------------

    def _empirical_upper_tail(self, rx: np.ndarray, ry: np.ndarray) -> float:
        """Compute empirical upper tail dependence coefficient.

        λ_U ≈ P(U > u | V > u) where U, V are pseudo-observations
        (empirical CDF transforms) and u = quantile_threshold.
        """
        u_x, u_y = self._pseudo_observations(rx, ry)
        threshold = self._config.quantile_threshold

        # Count joint exceedances
        x_exceed = u_x > threshold
        y_exceed = u_y > threshold

        n_y_exceed = np.sum(y_exceed)
        if n_y_exceed == 0:
            return 0.0

        joint = np.sum(x_exceed & y_exceed)
        return float(joint / n_y_exceed)

    def _empirical_lower_tail(self, rx: np.ndarray, ry: np.ndarray) -> float:
        """Compute empirical lower tail dependence coefficient.

        λ_L ≈ P(U ≤ 1-u | V ≤ 1-u) where u = quantile_threshold.
        """
        u_x, u_y = self._pseudo_observations(rx, ry)
        lower_threshold = 1.0 - self._config.quantile_threshold

        x_below = u_x <= lower_threshold
        y_below = u_y <= lower_threshold

        n_y_below = np.sum(y_below)
        if n_y_below == 0:
            return 0.0

        joint = np.sum(x_below & y_below)
        return float(joint / n_y_below)

    @staticmethod
    def _pseudo_observations(rx: np.ndarray, ry: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Convert raw returns to pseudo-observations (empirical CDF ranks).

        Ranks are scaled to (0, 1) via rank / (n + 1) to avoid 0 and 1.
        """
        from scipy.stats import rankdata

        n = len(rx)
        u_x = rankdata(rx) / (n + 1)
        u_y = rankdata(ry) / (n + 1)
        return u_x, u_y

    # ------------------------------------------------------------------
    # Clayton copula
    # ------------------------------------------------------------------

    @staticmethod
    def _fit_clayton(rx: np.ndarray, ry: np.ndarray) -> float | None:
        """Fit Clayton copula parameter θ via Kendall's tau.

        Relationship: τ = θ / (θ + 2)  →  θ = 2τ / (1 - τ).

        Returns None if fit is invalid (τ ≤ 0 or τ ≥ 1).
        """
        from scipy.stats import kendalltau

        tau, _ = kendalltau(rx, ry)

        if math.isnan(tau) or tau <= 0.0 or tau >= 1.0:
            return None

        theta = 2.0 * tau / (1.0 - tau)
        return float(theta)

    # ------------------------------------------------------------------
    # Classification
    # ------------------------------------------------------------------

    def _classify(self, lambda_upper: float) -> ContagionLevel:
        """Classify contagion level based on λ_U."""
        if lambda_upper > self._config.alert_threshold:
            return ContagionLevel.HIGH
        if lambda_upper > self._config.medium_threshold:
            return ContagionLevel.MEDIUM
        return ContagionLevel.LOW

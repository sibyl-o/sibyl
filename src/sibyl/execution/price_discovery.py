"""Hasbrouck information share for price discovery.

Measures the relative contribution of two trading venues (e.g., Kalshi vs
Polymarket) to the efficient price discovery process.  Based on the
variance decomposition of a Vector Error Correction Model (VECM).

When two venues trade the same underlying contract, their prices are
cointegrated (they share a common efficient price).  The Hasbrouck
information share quantifies how much of the variance in the efficient
price innovation comes from each venue.

- **High information share** on venue A → A leads price discovery
  (our orders on A should be more aggressive)
- **Low information share** → venue is a follower (better for maker
  positioning)

This is directly useful for cross-exchange arbitrage: route aggressive
orders to the price-discovery leader and passive orders to the follower.

Usage::

    pds = PriceDiscoveryShare(PriceDiscoveryConfig(window=200))
    for kalshi_mid, poly_mid in price_pairs:
        pds.update(kalshi_mid, poly_mid)
    result = pds.compute()
    if result:
        print(f"Kalshi IS: {result.venue1_share:.1%}")

References:
    Hasbrouck, J. (1995). "One Security, Many Markets: Determining
    the Contributions to Price Discovery." Journal of Finance, 50(4).
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class PriceDiscoveryConfig:
    """Configuration for Hasbrouck information share estimation."""

    window: int = 200  # rolling window of price observations
    min_observations: int = 30  # minimum observations before estimation
    n_lags: int = 1  # VAR lag order (1 is sufficient for most cases)

    def __post_init__(self) -> None:
        if self.window < 20:
            raise ValueError(f"window must be >= 20, got {self.window}")
        if self.min_observations < 10:
            raise ValueError(
                f"min_observations must be >= 10, got {self.min_observations}",
            )
        if self.n_lags < 1:
            raise ValueError(f"n_lags must be >= 1, got {self.n_lags}")


@dataclass(frozen=True, slots=True)
class PriceDiscoveryResult:
    """Result of Hasbrouck information share computation.

    Attributes:
        venue1_share: Information share of venue 1 (0 to 1).
        venue2_share: Information share of venue 2 (0 to 1).
        correlation: Contemporaneous correlation of price changes.
        mean_spread: Mean absolute price difference between venues (cents).
        n_observations: Number of observations used.
    """

    venue1_share: float
    venue2_share: float
    correlation: float
    mean_spread: float
    n_observations: int

    @property
    def is_valid(self) -> bool:
        """Check that shares are in [0, 1] and sum to ~1."""
        return (
            0.0 <= self.venue1_share <= 1.0
            and 0.0 <= self.venue2_share <= 1.0
            and abs(self.venue1_share + self.venue2_share - 1.0) < 0.01
        )


@dataclass(frozen=True, slots=True)
class PricePair:
    """Synchronized mid-price observation from two venues."""

    venue1_mid: float  # cents
    venue2_mid: float  # cents


class PriceDiscoveryShare:
    """Hasbrouck (1995) information share estimator.

    Maintains a rolling window of synchronized mid-price pairs from
    two venues and computes the variance decomposition of the common
    efficient price.

    The simplified approach:
    1. Compute price changes (returns) for each venue.
    2. Fit a VAR(p) on the returns.
    3. Compute the long-run impact matrix from the VAR coefficients.
    4. Decompose variance using the Cholesky factorization of the
       residual covariance matrix.

    When the residual correlation is low, the upper and lower bounds
    of the Hasbrouck IS converge, giving a unique decomposition.
    We report the midpoint of the bounds.
    """

    def __init__(self, config: PriceDiscoveryConfig | None = None) -> None:
        self._config = config or PriceDiscoveryConfig()
        self._buffer: deque[PricePair] = deque(
            maxlen=self._config.window,
        )

    @property
    def n_observations(self) -> int:
        """Number of price pairs in the buffer."""
        return len(self._buffer)

    def update(self, venue1_mid: float, venue2_mid: float) -> None:
        """Add a synchronized price pair observation.

        Args:
            venue1_mid: Mid-price at venue 1 (cents).
            venue2_mid: Mid-price at venue 2 (cents).
        """
        self._buffer.append(PricePair(venue1_mid=venue1_mid, venue2_mid=venue2_mid))

    def compute(self) -> PriceDiscoveryResult | None:
        """Compute Hasbrouck information shares.

        Returns:
            PriceDiscoveryResult, or None if insufficient data.
        """
        n = len(self._buffer)
        if n < self._config.min_observations:
            return None

        pairs = list(self._buffer)
        p1 = np.array([p.venue1_mid for p in pairs])
        p2 = np.array([p.venue2_mid for p in pairs])

        # Price changes (returns in cents)
        dp1 = np.diff(p1)
        dp2 = np.diff(p2)

        if len(dp1) < self._config.min_observations:
            return None

        # Check for degenerate series (constant prices)
        if np.std(dp1) < 1e-10 or np.std(dp2) < 1e-10:
            return None

        # Fit VAR(p) via OLS
        p = self._config.n_lags
        T = len(dp1)
        if T <= p + 1:
            return None

        # Construct lagged matrices
        # Y = [dp1[p:], dp2[p:]]^T  (2 x (T-p))
        # X = [dp1[p-1:T-1], dp2[p-1:T-1], ..., const]^T
        Y = np.column_stack([dp1[p:], dp2[p:]]).T  # (2, T-p)
        X_parts = []
        for lag in range(1, p + 1):
            X_parts.append(dp1[p - lag : T - lag])
            X_parts.append(dp2[p - lag : T - lag])
        X_parts.append(np.ones(T - p))  # intercept
        X = np.array(X_parts)  # (2*p+1, T-p)

        # OLS: B = Y @ X^T @ (X @ X^T)^{-1}
        try:
            XXT_inv = np.linalg.inv(X @ X.T)
        except np.linalg.LinAlgError:
            return None

        B = Y @ X.T @ XXT_inv  # (2, 2*p+1)

        # Residuals and covariance
        residuals = Y - B @ X  # (2, T-p)
        Sigma = np.cov(residuals)  # (2, 2)

        if Sigma.shape != (2, 2):
            return None

        # Long-run impact matrix: Psi = (I - A1 - A2 - ...)^{-1}
        # where Ai are the VAR coefficient matrices
        A_sum = np.zeros((2, 2))
        for lag in range(p):
            A_sum += B[:, 2 * lag : 2 * lag + 2]

        eye2 = np.eye(2)
        try:
            Psi = np.linalg.inv(eye2 - A_sum)
        except np.linalg.LinAlgError:
            return None

        # Hasbrouck information share via Cholesky decomposition
        # IS_i = (psi * C_i)^2 / (psi * Sigma * psi^T)
        # where C is the Cholesky factor of Sigma
        try:
            C = np.linalg.cholesky(Sigma)
        except np.linalg.LinAlgError:
            # Sigma not positive definite — add small ridge
            Sigma_reg = Sigma + 1e-8 * eye2
            try:
                C = np.linalg.cholesky(Sigma_reg)  # type: ignore[assignment]
            except np.linalg.LinAlgError:
                return None

        # Long-run impact vector: psi = [1, 1] @ Psi (row sums)
        psi = Psi.sum(axis=0)  # (2,)

        # Total long-run variance
        total_var = float(psi @ Sigma @ psi)
        if total_var <= 0:
            return None

        # Upper bound (venue 1 first in Cholesky ordering)
        psi_C = psi @ C
        is1_upper = float(psi_C[0] ** 2) / total_var

        # Lower bound (venue 2 first in Cholesky ordering)
        # Swap columns of Sigma and recompute Cholesky
        P = np.array([[0.0, 1.0], [1.0, 0.0]])  # permutation
        Sigma_swap = P @ Sigma @ P.T
        try:
            C_swap = np.linalg.cholesky(Sigma_swap)
        except np.linalg.LinAlgError:
            C_swap = C  # fallback

        psi_swap = psi @ P.T
        psi_C_swap = psi_swap @ C_swap
        is1_lower = 1.0 - float(psi_C_swap[0] ** 2) / total_var

        # Midpoint of bounds
        venue1_share = max(0.0, min(1.0, (is1_upper + is1_lower) / 2.0))
        venue2_share = 1.0 - venue1_share

        # Correlation of price changes
        correlation = float(np.corrcoef(dp1, dp2)[0, 1])

        # Mean absolute spread
        mean_spread = float(np.mean(np.abs(p1 - p2)))

        return PriceDiscoveryResult(
            venue1_share=venue1_share,
            venue2_share=venue2_share,
            correlation=correlation,
            mean_spread=mean_spread,
            n_observations=n,
        )

    def reset(self) -> None:
        """Clear the observation buffer."""
        self._buffer.clear()

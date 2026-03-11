"""Whalley-Wilmott hedging bandwidth for transaction cost optimization.

Computes the no-rebalance bandwidth around delta-neutral using the
Whalley-Wilmott (1997) asymptotic expansion. Inside the band, the cost
of rebalancing exceeds the risk reduction benefit.

Bandwidth formula:
    w = (3 * c * gamma * S / (2 * a))^(1/3)

where:
    c = proportional transaction cost (e.g. 0.001 = 10bps)
    gamma = option gamma
    S = spot price
    a = risk aversion coefficient

Optimal hedge frequency from Sepp (2013):
    f_opt = (3 * c * gamma * sigma^2 * S^2) / (2 * a * w^3)

Academic basis:
    Whalley & Wilmott (1997) -- "An asymptotic analysis of an optimal
        hedging model for option pricing with transaction costs."
    Sepp (2013) -- "When to hedge: optimal rebalancing frequency."
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BandwidthResult:
    """Result of Whalley-Wilmott bandwidth computation."""

    bandwidth: float  # Half-width of the no-trade zone in delta units
    optimal_frequency: float  # Optimal hedge events per day
    cost_per_rebalance: float  # Expected cost of one rebalance in price units


class WhalleyWilmottBandwidth:
    """Compute optimal hedging bandwidth for transaction-cost-aware rebalancing.

    Parameters:
        transaction_cost: Proportional cost per unit traded (e.g. 0.001 = 10bps).
        risk_aversion: Risk aversion parameter (higher = tighter band).
            Typical range: 1.0 (aggressive) to 10.0 (conservative).
    """

    def __init__(
        self,
        transaction_cost: float = 0.001,
        risk_aversion: float = 3.0,
    ) -> None:
        if transaction_cost < 0:
            raise ValueError(f"transaction_cost must be >= 0, got {transaction_cost}")
        if risk_aversion <= 0:
            raise ValueError(f"risk_aversion must be > 0, got {risk_aversion}")
        self._cost = transaction_cost
        self._risk_aversion = risk_aversion

    def bandwidth(self, gamma: float, spot: float) -> float:
        """Compute the no-trade bandwidth in delta units.

        Args:
            gamma: Option gamma (d^2V/dS^2).
            spot: Current spot price.

        Returns:
            Half-width of the no-trade zone around delta-neutral.
            Rebalance only when |delta_deviation| > bandwidth.
        """
        if gamma <= 0 or spot <= 0 or self._cost <= 0:
            return 0.0

        # w = (3*c*gamma*S / 2*a)^(1/3)
        numerator = 3.0 * self._cost * gamma * spot
        denominator = 2.0 * self._risk_aversion
        return math.pow(numerator / denominator, 1.0 / 3.0)

    def optimal_hedge_frequency(
        self,
        gamma: float,
        spot: float,
        vol: float,
        dt: float = 1.0 / 252.0,
    ) -> float:
        """Compute optimal rebalancing frequency (events per day).

        Based on Sepp (2013) derivation of optimal rebalancing rate
        under proportional transaction costs.

        Args:
            gamma: Option gamma.
            spot: Current spot price.
            vol: Annualized volatility (decimal, e.g. 0.20).
            dt: Time step (fraction of year). Default 1/252.

        Returns:
            Optimal number of hedge events per day.
        """
        w = self.bandwidth(gamma, spot)
        if w <= 0 or vol <= 0 or dt <= 0:
            return 0.0

        # Variance of delta change per dt: gamma^2 * S^2 * sigma^2 * dt
        delta_variance = (gamma * spot * vol) ** 2 * dt
        if delta_variance <= 0:
            return 0.0

        # Expected time to hit boundary: w^2 / (2 * delta_variance)
        mean_time_to_boundary = w**2 / (2.0 * delta_variance)
        if mean_time_to_boundary <= 0:
            return 0.0

        return 1.0 / mean_time_to_boundary

    def compute(
        self,
        gamma: float,
        spot: float,
        vol: float = 0.20,
        dt: float = 1.0 / 252.0,
    ) -> BandwidthResult:
        """Full computation returning bandwidth, frequency, and cost."""
        bw = self.bandwidth(gamma, spot)
        freq = self.optimal_hedge_frequency(gamma, spot, vol, dt)
        cost_per = self._cost * spot * bw  # Expected cost per rebalance

        return BandwidthResult(
            bandwidth=bw,
            optimal_frequency=freq,
            cost_per_rebalance=cost_per,
        )

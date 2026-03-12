"""Huang-Stoll spread decomposition.

Decomposes the bid-ask spread into three components (Huang & Stoll, 1997):

    Spread = Adverse Selection + Inventory + Order Processing

This tells us *why* the spread is wide:
- **Adverse selection (alpha)**: Market maker compensating for informed traders.
  High alpha = toxic flow, our limit orders get picked off.
- **Inventory (beta)**: Market maker compensating for inventory risk.
  High beta = market maker is positioned, spread widens to discourage.
- **Order processing (1 - alpha - beta)**: Fixed cost of making markets.
  This is the "clean" spread component.

The decomposition uses the realized spread (trade price vs future midpoint)
and the covariance structure of trade directions to separate the components.

Usage::

    decomp = SpreadDecomposition(SpreadDecompositionConfig(window=100))
    for obs in observations:
        decomp.update(obs)
    result = decomp.decompose()
    print(f"Adverse selection: {result.adverse_selection:.1%}")
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SpreadObservation:
    """Single trade observation for spread decomposition.

    Args:
        timestamp: Epoch seconds.
        trade_price: Execution price.
        bid: Best bid at time of trade.
        ask: Best ask at time of trade.
        direction: +1 for buyer-initiated, -1 for seller-initiated.
    """

    timestamp: float
    trade_price: float
    bid: float
    ask: float
    direction: int  # +1 buy, -1 sell


@dataclass
class SpreadDecompositionConfig:
    """Configuration for Huang-Stoll decomposition."""

    window: int = 100
    min_observations: int = 30

    def __post_init__(self) -> None:
        if self.window < 10:
            raise ValueError(f"window must be >= 10, got {self.window}")
        if self.min_observations < 5:
            raise ValueError(
                f"min_observations must be >= 5, got {self.min_observations}",
            )


@dataclass(frozen=True, slots=True)
class SpreadDecompositionResult:
    """Result of Huang-Stoll spread decomposition.

    Components sum to 1.0 (fractions of the quoted spread):
        adverse_selection + inventory + order_processing = 1.0
    """

    adverse_selection: float  # alpha: informed trading component
    inventory: float  # beta: inventory risk component
    order_processing: float  # 1 - alpha - beta: fixed costs
    mean_spread: float  # average quoted spread in the window
    n_observations: int

    @property
    def is_valid(self) -> bool:
        """Check if decomposition produced valid fractions."""
        return (
            0.0 <= self.adverse_selection <= 1.0
            and 0.0 <= self.inventory <= 1.0
            and 0.0 <= self.order_processing <= 1.0
        )


class SpreadDecomposition:
    """Huang-Stoll (1997) spread decomposition estimator.

    Maintains a rolling window of trade observations and decomposes
    the quoted spread into adverse selection, inventory, and order
    processing components using the realized spread methodology.
    """

    def __init__(
        self,
        config: SpreadDecompositionConfig | None = None,
    ) -> None:
        self._config = config or SpreadDecompositionConfig()
        self._buffer: deque[SpreadObservation] = deque(
            maxlen=self._config.window,
        )

    @property
    def n_observations(self) -> int:
        return len(self._buffer)

    def update(self, obs: SpreadObservation) -> None:
        """Add a trade observation to the rolling window."""
        self._buffer.append(obs)

    def decompose(self) -> SpreadDecompositionResult | None:
        """Perform the Huang-Stoll decomposition on the current window.

        Returns:
            SpreadDecompositionResult, or None if insufficient data.
        """
        n = len(self._buffer)
        if n < self._config.min_observations:
            return None

        obs = list(self._buffer)

        # Quoted spread and midpoints
        spreads = np.array([o.ask - o.bid for o in obs])
        midpoints = np.array([(o.ask + o.bid) / 2.0 for o in obs])
        directions = np.array([o.direction for o in obs], dtype=np.float64)
        trade_prices = np.array([o.trade_price for o in obs])

        mean_spread = float(np.mean(spreads))
        if mean_spread <= 0:
            return None

        # Realized spread: trade price relative to subsequent midpoint
        # RS_t = direction_t * (trade_price_t - midpoint_{t+1})
        # Effective spread: direction_t * (trade_price_t - midpoint_t)
        effective_spread = directions * (trade_prices - midpoints)

        # Realized spread uses next midpoint (need t+1)
        realized_spread = directions[:-1] * (trade_prices[:-1] - midpoints[1:])

        # Adverse selection = mean(realized_spread) / mean(effective_spread)
        mean_effective = float(np.mean(effective_spread))
        mean_realized = float(np.mean(realized_spread))

        if abs(mean_effective) < 1e-10:
            return None

        # Price impact = effective - realized = adverse selection cost
        # alpha = (effective - realized) / effective
        # = 1 - realized/effective
        alpha_raw = 1.0 - mean_realized / mean_effective

        # Inventory component from serial correlation of trade directions
        # Huang-Stoll: beta estimated from autocorrelation of q_t
        if len(directions) > 1:
            # Serial covariance of trade directions
            dir_autocov = float(np.mean(directions[:-1] * directions[1:]))
            dir_var = float(np.mean(directions**2))
            if abs(dir_var) > 1e-10:
                rho = dir_autocov / dir_var
                # In Huang-Stoll, inventory = -(1 + rho) / 2
                # adjusted to be a fraction of spread
                beta_raw = max(0.0, -(1.0 + rho) / 2.0)
            else:
                beta_raw = 0.0
        else:
            beta_raw = 0.0

        # Clamp components to valid range
        alpha = max(0.0, min(1.0, alpha_raw))
        beta = max(0.0, min(1.0 - alpha, beta_raw))
        gamma = 1.0 - alpha - beta

        return SpreadDecompositionResult(
            adverse_selection=alpha,
            inventory=beta,
            order_processing=gamma,
            mean_spread=mean_spread,
            n_observations=n,
        )

"""Avellaneda-Stoikov (2008) optimal market making.

Computes the optimal bid and ask quotes for a market maker who manages
inventory risk over a finite time horizon.  Two key formulas:

1. **Reservation price** — the market maker's private valuation,
   adjusted for inventory risk:

       r(s, q, t) = s - q * gamma * sigma^2 * (T - t)

   where *s* is the mid-price, *q* is inventory, *gamma* is risk aversion,
   *sigma* is volatility, and *(T - t)* is time remaining.

2. **Optimal spread** — the total bid-ask spread around the reservation
   price:

       delta = gamma * sigma^2 * (T - t) + (2 / gamma) * ln(1 + gamma / k)

   where *k* is the order arrival intensity (higher = tighter spreads).

The reservation price shifts quotes toward inventory reduction (same
effect as linear skew, but derived from optimal control theory).  The
spread widens with volatility and inventory risk, and tightens when
order flow is strong (high *k*).

This module provides the pure math; it does NOT subclass MarketMaker.
Instead, it can be composed into MarketMaker via a config flag or used
as a standalone quoting engine.

Usage::

    as_model = AvellanedaStoikov(AvellanedaStoikovConfig(
        gamma=0.1, sigma=2.0, k=0.5, horizon_seconds=3600,
    ))
    quotes = as_model.compute_quotes(
        mid_cents=50, inventory=5, elapsed_seconds=1800,
    )
    print(f"Bid: {quotes.bid_cents}, Ask: {quotes.ask_cents}")

References:
    Avellaneda, M. & Stoikov, S. (2008). "High-frequency trading in a
    limit order book." Quantitative Finance, 8(3), 217-224.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class AvellanedaStoikovConfig:
    """Parameters for the Avellaneda-Stoikov market making model.

    Attributes:
        gamma: Inventory risk aversion. Higher = more aggressive
            inventory reduction. Units: 1/cents.
        sigma: Asset volatility in cents per unit time. For prediction
            markets, this is the standard deviation of mid-price changes.
        k: Order arrival intensity (Poisson rate). Higher = tighter
            spread (more competition). Units: orders/second.
        horizon_seconds: Total time horizon for inventory management.
            At T, inventory must be flat (or we accept residual risk).
        min_spread_cents: Floor on total spread.
        max_spread_cents: Cap on total spread.
    """

    gamma: float = 0.001  # risk aversion (per-cent scale for prediction markets)
    sigma: float = 0.5  # volatility (cents per root-second, ~1-2 cent moves per minute)
    k: float = 0.1  # order arrival intensity (predictions markets are thinner)
    horizon_seconds: float = 3600.0  # 1 hour
    min_spread_cents: int = 2
    max_spread_cents: int = 20

    def __post_init__(self) -> None:
        if self.gamma <= 0:
            raise ValueError(f"gamma must be > 0, got {self.gamma}")
        if self.sigma <= 0:
            raise ValueError(f"sigma must be > 0, got {self.sigma}")
        if self.k <= 0:
            raise ValueError(f"k must be > 0, got {self.k}")
        if self.horizon_seconds <= 0:
            raise ValueError(
                f"horizon_seconds must be > 0, got {self.horizon_seconds}",
            )


@dataclass(frozen=True, slots=True)
class ASQuotes:
    """Optimal bid/ask quotes from the AS model.

    Attributes:
        bid_cents: Optimal bid price (integer cents, clamped to [1, 99]).
        ask_cents: Optimal ask price (integer cents, clamped to [1, 99]).
        reservation_cents: Reservation price (may be fractional).
        optimal_spread_cents: Raw optimal spread before clamping.
        time_remaining_frac: Fraction of horizon remaining.
    """

    bid_cents: int | None
    ask_cents: int | None
    reservation_cents: float
    optimal_spread_cents: float
    time_remaining_frac: float

    @property
    def is_valid(self) -> bool:
        """Check that bid < ask and both in valid range."""
        if self.bid_cents is None or self.ask_cents is None:
            return False
        return 1 <= self.bid_cents < self.ask_cents <= 99


class AvellanedaStoikov:
    """Avellaneda-Stoikov (2008) optimal quoting model.

    Stateless: all state (mid, inventory, time) is passed in per call.
    Can be shared across contracts with different parameters by creating
    multiple instances.
    """

    def __init__(self, config: AvellanedaStoikovConfig | None = None) -> None:
        self._config = config or AvellanedaStoikovConfig()

    @property
    def config(self) -> AvellanedaStoikovConfig:
        return self._config

    def reservation_price(
        self,
        mid_cents: float,
        inventory: float,
        elapsed_seconds: float,
    ) -> float:
        """Compute the reservation (indifference) price.

        r = s - q * gamma * sigma^2 * (T - t)

        Args:
            mid_cents: Current mid-price in cents.
            inventory: Net position (positive = long).
            elapsed_seconds: Time elapsed since start.

        Returns:
            Reservation price in cents (can be fractional).
        """
        T = self._config.horizon_seconds
        t = min(elapsed_seconds, T)
        tau = T - t  # time remaining

        gamma = self._config.gamma
        sigma = self._config.sigma

        return mid_cents - inventory * gamma * sigma * sigma * tau

    def optimal_spread(self, elapsed_seconds: float) -> float:
        """Compute the optimal total spread.

        delta = gamma * sigma^2 * (T - t) + (2 / gamma) * ln(1 + gamma / k)

        Args:
            elapsed_seconds: Time elapsed since start.

        Returns:
            Optimal total spread in cents (can be fractional).
        """
        T = self._config.horizon_seconds
        t = min(elapsed_seconds, T)
        tau = T - t

        gamma = self._config.gamma
        sigma = self._config.sigma
        k = self._config.k

        time_component = gamma * sigma * sigma * tau
        intensity_component = (2.0 / gamma) * math.log(1.0 + gamma / k)

        return time_component + intensity_component

    def compute_quotes(
        self,
        mid_cents: float,
        inventory: float,
        elapsed_seconds: float,
    ) -> ASQuotes:
        """Compute optimal bid and ask quotes.

        Args:
            mid_cents: Current mid-price (cents).
            inventory: Net position (positive = long).
            elapsed_seconds: Time elapsed since start.

        Returns:
            ASQuotes with optimal bid/ask and diagnostics.
        """
        T = self._config.horizon_seconds
        t = min(elapsed_seconds, T)
        tau_frac = (T - t) / T if T > 0 else 0.0

        reservation = self.reservation_price(mid_cents, inventory, elapsed_seconds)
        spread = self.optimal_spread(elapsed_seconds)

        # Clamp spread
        spread = max(self._config.min_spread_cents, min(self._config.max_spread_cents, spread))
        half_spread = spread / 2.0

        bid_raw = reservation - half_spread
        ask_raw = reservation + half_spread

        bid = _clamp_price(bid_raw)
        ask = _clamp_price(ask_raw)

        # Ensure no crossed quotes
        if bid is not None and ask is not None and bid >= ask:
            mid_int = round(reservation)
            bid = _clamp_price(mid_int - 1)
            ask = _clamp_price(mid_int + 1)

        return ASQuotes(
            bid_cents=bid,
            ask_cents=ask,
            reservation_cents=reservation,
            optimal_spread_cents=spread,
            time_remaining_frac=tau_frac,
        )


def _clamp_price(price: float) -> int | None:
    """Clamp to valid prediction market range [1, 99]."""
    rounded = round(price)
    if rounded < 1 or rounded > 99:
        return None
    return rounded

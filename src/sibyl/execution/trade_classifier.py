"""Lee-Ready trade classification algorithm.

Classifies individual trades as buyer- or seller-initiated using two
complementary rules (Lee & Ready, 1991):

1. **Quote test**: Compare trade price to midpoint.
   - Price > midpoint → buyer-initiated (+1)
   - Price < midpoint → seller-initiated (-1)
   - Price == midpoint → indeterminate (fall through to tick test)

2. **Tick test**: Compare trade price to previous trade price.
   - Price > prev → uptick → buyer-initiated (+1)
   - Price < prev → downtick → seller-initiated (-1)
   - Price == prev → use last non-zero tick direction (zero-tick rule)

The hybrid Lee-Ready rule applies the quote test first, falling back
to the tick test only when the trade executes exactly at the midpoint.

This classification feeds:
- VPIN estimator (risk/vpin_gate.py) — replaces naive exchange-side flag
- SpreadDecomposition — provides trade direction for Huang-Stoll
- Order flow toxicity metrics

Usage::

    classifier = TradeClassifier()
    for trade, bid, ask in data:
        direction = classifier.classify(trade_price=trade, bid=bid, ask=ask)
        vpin.update(price_cents=trade, volume=1, side="buy" if direction == 1 else "sell")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClassifiedTrade:
    """Result of trade classification."""

    price: float
    direction: int  # +1 buyer, -1 seller, 0 indeterminate
    method: str  # "quote", "tick", or "indeterminate"


class TradeClassifier:
    """Lee-Ready (1991) trade classification.

    Maintains the previous trade price and last non-zero tick direction
    for the zero-tick rule. Call :meth:`classify` sequentially on each
    trade in chronological order.
    """

    def __init__(self) -> None:
        self._prev_price: float | None = None
        self._last_tick: int = 0  # last non-zero tick direction

    @property
    def prev_price(self) -> float | None:
        """Previous trade price, or None if no trades seen."""
        return self._prev_price

    @property
    def last_tick_direction(self) -> int:
        """Last non-zero tick direction (+1 or -1), or 0 if none."""
        return self._last_tick

    def classify(
        self,
        trade_price: float,
        bid: float,
        ask: float,
    ) -> ClassifiedTrade:
        """Classify a single trade as buyer- or seller-initiated.

        Args:
            trade_price: Execution price.
            bid: Best bid at time of trade.
            ask: Best ask at time of trade.

        Returns:
            ClassifiedTrade with direction and classification method.
        """
        midpoint = (bid + ask) / 2.0

        # Step 1: Quote test
        if trade_price > midpoint:
            direction = 1
            method = "quote"
        elif trade_price < midpoint:
            direction = -1
            method = "quote"
        else:
            # Step 2: Tick test (trade at midpoint)
            direction, method = self._tick_test(trade_price)

        # Update tick state
        if self._prev_price is not None:
            tick = _sign(trade_price - self._prev_price)
            if tick != 0:
                self._last_tick = tick
        self._prev_price = trade_price

        return ClassifiedTrade(
            price=trade_price,
            direction=direction,
            method=method,
        )

    def classify_batch(
        self,
        trade_prices: list[float],
        bids: list[float],
        asks: list[float],
    ) -> list[ClassifiedTrade]:
        """Classify a batch of trades in chronological order.

        Args:
            trade_prices: List of execution prices.
            bids: List of best bids at time of each trade.
            asks: List of best asks at time of each trade.

        Returns:
            List of ClassifiedTrade in same order.
        """
        if not (len(trade_prices) == len(bids) == len(asks)):
            raise ValueError(
                "trade_prices, bids, and asks must have the same length",
            )
        return [
            self.classify(p, b, a)
            for p, b, a in zip(trade_prices, bids, asks)
        ]

    def reset(self) -> None:
        """Reset the classifier state."""
        self._prev_price = None
        self._last_tick = 0

    def _tick_test(self, trade_price: float) -> tuple[int, str]:
        """Apply tick test when quote test is indeterminate."""
        if self._prev_price is None:
            return 0, "indeterminate"

        tick = _sign(trade_price - self._prev_price)
        if tick != 0:
            return tick, "tick"

        # Zero-tick: use last non-zero tick direction
        if self._last_tick != 0:
            return self._last_tick, "tick"

        return 0, "indeterminate"


def _sign(x: float) -> int:
    """Return +1, -1, or 0."""
    if x > 0:
        return 1
    elif x < 0:
        return -1
    return 0

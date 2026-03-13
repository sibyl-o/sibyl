"""Track post-bet live line movement quality.

Monitors min/max price movement after order execution to measure how
much the line moves for or against the bettor.  Adverse movement
(line moving against the bettor after entry) indicates poor execution
timing or adverse selection; favorable movement confirms edge.

Usage::

    tracker = LiveLineTracker()
    tracker.register_bet("KXBTC-260220-T100000", entry_price=55, side="yes")
    tracker.update_price("KXBTC-260220-T100000", 52)  # adverse
    tracker.update_price("KXBTC-260220-T100000", 60)  # favorable
    quality = tracker.get_quality("KXBTC-260220-T100000")
    print(quality.adverse_move_bps)   # worst drop from entry
    print(quality.favorable_move_bps) # best rise from entry
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass
class BetQuality:
    """Post-bet line movement quality for a single contract.

    Tracks the worst and best price movements observed after entry,
    relative to the entry price and side.

    Attributes:
        contract_id: The tracked contract.
        entry_price: Price in cents at time of bet (1-99).
        min_price_after: Lowest price observed after entry.
        max_price_after: Highest price observed after entry.
        current_price: Most recent price update.
        n_updates: Number of price updates received.
        side: Position side ("yes" or "no").
    """

    contract_id: str
    entry_price: int
    min_price_after: int
    max_price_after: int
    current_price: int
    n_updates: int
    side: str  # "yes" | "no"

    @property
    def adverse_move_bps(self) -> float:
        """Basis points of worst adverse move after entry.

        For YES bets, adverse = price dropping below entry.
        For NO bets, adverse = price rising above entry (NO value drops).
        Returns 0.0 if no adverse move occurred.
        """
        if self.side == "yes":
            raw = (self.entry_price - self.min_price_after) * 100.0 / max(1, self.entry_price)
        else:
            raw = (self.max_price_after - self.entry_price) * 100.0 / max(1, 100 - self.entry_price)
        return max(0.0, raw)

    @property
    def favorable_move_bps(self) -> float:
        """Basis points of best favorable move after entry.

        For YES bets, favorable = price rising above entry.
        For NO bets, favorable = price dropping below entry (NO value rises).
        Returns 0.0 if no favorable move occurred.
        """
        if self.side == "yes":
            raw = (self.max_price_after - self.entry_price) * 100.0 / max(1, self.entry_price)
        else:
            raw = (self.entry_price - self.min_price_after) * 100.0 / max(1, 100 - self.entry_price)
        return max(0.0, raw)


class LiveLineTracker:
    """Track live line movement quality for active bets.

    Maintains an LRU-evicted dictionary of tracked bets.  Each bet
    records entry price and tracks min/max/current prices as updates
    arrive.

    Args:
        max_tracked: Maximum number of bets to track simultaneously.
            When exceeded, the oldest bet is evicted (LRU order).
    """

    def __init__(self, max_tracked: int = 1000) -> None:
        self._max_tracked = max_tracked
        self._bets: OrderedDict[str, BetQuality] = OrderedDict()

    def register_bet(self, contract_id: str, entry_price: int, side: str) -> None:
        """Start tracking a new bet.

        Args:
            contract_id: Contract identifier.
            entry_price: Execution price in cents (1-99).
            side: "yes" or "no".
        """
        if side not in ("yes", "no"):
            raise ValueError(f"side must be 'yes' or 'no', got {side!r}")

        # Evict oldest if at capacity
        while len(self._bets) >= self._max_tracked:
            self._bets.popitem(last=False)

        self._bets[contract_id] = BetQuality(
            contract_id=contract_id,
            entry_price=entry_price,
            min_price_after=entry_price,
            max_price_after=entry_price,
            current_price=entry_price,
            n_updates=0,
            side=side,
        )

    def update_price(self, contract_id: str, price: int) -> None:
        """Feed a price update for a tracked contract.

        Updates min/max/current prices.  Ignored if contract is not tracked.

        Args:
            contract_id: Contract identifier.
            price: Current market price in cents.
        """
        bq = self._bets.get(contract_id)
        if bq is None:
            return

        bq.min_price_after = min(bq.min_price_after, price)
        bq.max_price_after = max(bq.max_price_after, price)
        bq.current_price = price
        bq.n_updates += 1

    def get_quality(self, contract_id: str) -> BetQuality | None:
        """Get quality metrics for a tracked bet.

        Returns None if the contract is not being tracked.
        """
        return self._bets.get(contract_id)

    def summary(self) -> dict[str, float]:
        """Aggregate quality stats across all tracked bets.

        Returns:
            Dict with mean_adverse_bps, mean_favorable_bps, and count.
        """
        if not self._bets:
            return {"mean_adverse_bps": 0.0, "mean_favorable_bps": 0.0, "count": 0}

        adverse = [bq.adverse_move_bps for bq in self._bets.values()]
        favorable = [bq.favorable_move_bps for bq in self._bets.values()]
        return {
            "mean_adverse_bps": sum(adverse) / len(adverse),
            "mean_favorable_bps": sum(favorable) / len(favorable),
            "count": len(self._bets),
        }

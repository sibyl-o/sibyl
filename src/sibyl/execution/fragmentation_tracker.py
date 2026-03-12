"""Cross-platform price fragmentation tracker.

Persistently tracks price divergence between matched contracts across
exchanges.  Exposes a rolling fragmentation metric and a directional
routing signal indicating which exchange consistently offers the better
price.

This complements :class:`LatencyArbDetector` (per-tick divergence with
cooldown) by maintaining a rolling *persistent* view of venue quality.

Usage::

    tracker = FragmentationTracker()
    tracker.update(FragmentationRecord(
        contract_id="BTC-2026-JUN-90K",
        matched_id="poly-btc-90k-jun",
        exchange_a="kalshi", exchange_b="polymarket",
        price_a=55, price_b=53, spread_bps=370.4, timestamp=time.monotonic(),
    ))
    print(tracker.get_fragmentation("BTC-2026-JUN-90K"))  # rolling mean BPS
    print(tracker.get_routing_signal("BTC-2026-JUN-90K"))  # "exchange_a"
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FragmentationRecord:
    """Single observation of cross-platform price divergence."""

    contract_id: str
    matched_id: str  # cross-exchange matched contract
    exchange_a: str
    exchange_b: str
    price_a: int  # cents
    price_b: int  # cents
    spread_bps: float  # basis points divergence
    timestamp: float


class FragmentationTracker:
    """Rolling tracker of cross-platform price divergence for matched contracts.

    Maintains a bounded deque of :class:`FragmentationRecord` per contract
    pair.  Provides:

    - ``get_fragmentation(contract_id)`` — rolling mean spread in BPS
    - ``get_routing_signal(contract_id)`` — which exchange has consistently
      lower (better) prices
    - ``is_fragmented(contract_id)`` — whether rolling divergence exceeds
      the alert threshold

    Parameters
    ----------
    window_size:
        Maximum records to keep per contract pair.
    alert_threshold_bps:
        BPS above which ``is_fragmented()`` returns True.
    """

    def __init__(
        self,
        window_size: int = 100,
        alert_threshold_bps: float = 200.0,
    ) -> None:
        if window_size < 1:
            raise ValueError(f"window_size must be >= 1, got {window_size}")
        if alert_threshold_bps < 0:
            raise ValueError(
                f"alert_threshold_bps must be >= 0, got {alert_threshold_bps}"
            )
        self._window_size = window_size
        self._alert_threshold_bps = alert_threshold_bps
        self._history: dict[str, deque[FragmentationRecord]] = {}

    def update(self, record: FragmentationRecord) -> None:
        """Add a fragmentation observation.

        Maintains a bounded deque per ``contract_id``.
        """
        if record.contract_id not in self._history:
            self._history[record.contract_id] = deque(maxlen=self._window_size)
        self._history[record.contract_id].append(record)

    def get_fragmentation(self, contract_id: str) -> float:
        """Rolling mean spread in BPS for a contract.

        Returns 0.0 if no history exists.
        """
        records = self._history.get(contract_id)
        if not records:
            return 0.0
        return sum(r.spread_bps for r in records) / len(records)

    def is_fragmented(self, contract_id: str) -> bool:
        """Whether rolling divergence exceeds the alert threshold."""
        return self.get_fragmentation(contract_id) >= self._alert_threshold_bps

    def get_routing_signal(self, contract_id: str) -> str:
        """Determine which exchange consistently has the better (lower) price.

        Returns ``"exchange_a"``, ``"exchange_b"``, or ``"neutral"`` based on
        which exchange has lower prices more often in the rolling window.
        """
        records = self._history.get(contract_id)
        if not records:
            return "neutral"

        a_better = sum(1 for r in records if r.price_a < r.price_b)
        b_better = sum(1 for r in records if r.price_b < r.price_a)

        if a_better == b_better:
            return "neutral"
        if a_better > b_better:
            return "exchange_a"
        return "exchange_b"

    def contract_ids(self) -> list[str]:
        """Return all tracked contract IDs."""
        return list(self._history.keys())

    @property
    def stats(self) -> dict[str, int]:
        """Summary statistics."""
        total_records = sum(len(d) for d in self._history.values())
        fragmented = sum(
            1 for cid in self._history if self.is_fragmented(cid)
        )
        return {
            "tracked_contracts": len(self._history),
            "total_records": total_records,
            "fragmented_contracts": fragmented,
        }

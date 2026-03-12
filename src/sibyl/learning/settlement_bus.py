"""Settlement event bus — lightweight pub/sub for settlement outcomes.

Subscribers implement the SettlementSubscriber protocol (just an
``on_settlement`` method). The bus isolates exceptions so one subscriber
crashing does not block others.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SettlementEvent:
    """Immutable record of a settled contract outcome."""

    contract_id: str
    predicted_prob: float
    outcome: bool
    realized_pnl_cents: int
    side: str
    domain: str
    settled_at: datetime


@runtime_checkable
class SettlementSubscriber(Protocol):
    """Any object with an ``on_settlement`` method."""

    def on_settlement(self, event: SettlementEvent) -> None: ...


class SettlementBus:
    """Publish settlement events to registered subscribers."""

    def __init__(self) -> None:
        self._subscribers: list[SettlementSubscriber] = []

    def subscribe(self, subscriber: SettlementSubscriber) -> None:
        self._subscribers.append(subscriber)
        logger.info("settlement_subscribe %s", type(subscriber).__name__)

    def publish(self, event: SettlementEvent) -> None:
        logger.debug(
            "settlement_publish %s to %d subscribers",
            event.contract_id,
            len(self._subscribers),
        )
        for sub in self._subscribers:
            try:
                sub.on_settlement(event)
            except Exception:
                logger.exception(
                    "Subscriber %s failed on %s",
                    type(sub).__name__,
                    event.contract_id,
                )

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

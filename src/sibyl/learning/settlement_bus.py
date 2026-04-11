"""Settlement event bus — lightweight pub/sub for settlement outcomes.

Subscribers implement the SettlementSubscriber protocol (just an
``on_settlement`` method). The bus isolates exceptions so one subscriber
crashing does not block others.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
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

    _MAX_RETRIES = 3
    _MAX_RETRY_QUEUE = 1000

    def __init__(self) -> None:
        self._subscribers: list[SettlementSubscriber] = []
        self._total_failures: int = 0
        self._retry_queue: deque[tuple[SettlementEvent, SettlementSubscriber, int]] = deque(
            maxlen=self._MAX_RETRY_QUEUE,
        )
        self._lock = threading.Lock()

    def subscribe(self, subscriber: SettlementSubscriber) -> None:
        self._subscribers.append(subscriber)
        logger.info("settlement_subscribe %s", type(subscriber).__name__)

    def publish(self, event: SettlementEvent) -> None:
        # Snapshot subscriber list and drain retry queue under lock,
        # then release lock before iterating — prevents slow subscribers
        # from blocking other publishers.
        with self._lock:
            subs = list(self._subscribers)
            self._drain_retry_queue()

        logger.debug(
            "settlement_publish %s to %d subscribers",
            event.contract_id,
            len(subs),
        )

        failed: list[str] = []
        for sub in subs:
            try:
                sub.on_settlement(event)
            except Exception:
                failed.append(type(sub).__name__)
                logger.exception(
                    "Subscriber %s failed on %s",
                    type(sub).__name__,
                    event.contract_id,
                )
                with self._lock:
                    self._retry_queue.append((event, sub, 1))
        if failed:
            with self._lock:
                self._total_failures += len(failed)
            logger.warning(
                "settlement_delivery_failures: %d/%d subscribers failed for %s: %s",
                len(failed),
                len(subs),
                event.contract_id,
                ", ".join(failed),
            )

    def _drain_retry_queue(self) -> None:
        """Attempt to redeliver previously failed events."""
        if not self._retry_queue:
            return
        pending = list(self._retry_queue)
        self._retry_queue.clear()
        for event, sub, attempt in pending:
            try:
                sub.on_settlement(event)
                logger.info(
                    "Retry succeeded: %s → %s (attempt %d)",
                    event.contract_id,
                    type(sub).__name__,
                    attempt,
                )
            except Exception:
                if attempt < self._MAX_RETRIES:
                    self._retry_queue.append((event, sub, attempt + 1))
                else:
                    logger.error(
                        "Retry exhausted (%d attempts): %s → %s, discarding",
                        self._MAX_RETRIES,
                        event.contract_id,
                        type(sub).__name__,
                    )

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def total_failures(self) -> int:
        """Total number of failed subscriber deliveries since creation."""
        return self._total_failures

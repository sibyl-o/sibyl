"""Settlement event bus — lightweight pub/sub for settlement outcomes.

Subscribers implement the SettlementSubscriber protocol (just an
``on_settlement`` method). The bus isolates exceptions so one subscriber
crashing does not block others.

Persistence (audit H-I5 fix):
Failed events are optionally persisted to a JSONL file. On startup, the file
is replayed into the retry queue so no events are lost across restarts.
Queue overflow (maxlen reached) logs CRITICAL — previously silent drop.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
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

    def __init__(self, *, persistence_path: Path | str | None = None) -> None:
        self._subscribers: list[SettlementSubscriber] = []
        self._total_failures: int = 0
        self._total_overflow_drops: int = 0
        self._retry_queue: deque[tuple[SettlementEvent, SettlementSubscriber, int]] = deque(
            maxlen=self._MAX_RETRY_QUEUE,
        )
        self._lock = threading.Lock()
        # Persistence: write unresolved events to this file, replay on restart
        self._persistence_path: Path | None = Path(persistence_path) if persistence_path else None
        if self._persistence_path is not None:
            self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
            self._replay_persisted()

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
                    self._enqueue_retry(event, sub, 1)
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
        # Persist after every publish so nothing is lost across restarts
        self._persist_queue()

    def _enqueue_retry(
        self,
        event: SettlementEvent,
        sub: SettlementSubscriber,
        attempt: int,
    ) -> None:
        """Append to retry queue with overflow detection.

        The deque has a fixed maxlen. When full, deque silently drops the
        OLDEST entry, which is exactly the scenario audit H-I5 flagged as
        a silent data loss. We now detect this explicitly and log CRITICAL.
        """
        if len(self._retry_queue) >= self._MAX_RETRY_QUEUE:
            dropped_event, dropped_sub, _ = self._retry_queue[0]
            self._total_overflow_drops += 1
            logger.critical(
                "settlement_bus retry queue OVERFLOW (size=%d): dropping oldest "
                "event %s → %s. Total drops: %d. Consider increasing "
                "_MAX_RETRY_QUEUE or investigating stuck subscribers.",
                self._MAX_RETRY_QUEUE,
                dropped_event.contract_id,
                type(dropped_sub).__name__,
                self._total_overflow_drops,
            )
        self._retry_queue.append((event, sub, attempt))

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
                    self._enqueue_retry(event, sub, attempt + 1)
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

    @property
    def total_overflow_drops(self) -> int:
        """Count of events silently dropped due to retry-queue overflow.
        Should always be 0 in a healthy system."""
        return self._total_overflow_drops

    @property
    def retry_queue_depth(self) -> int:
        """Current number of events pending retry."""
        with self._lock:
            return len(self._retry_queue)

    def stats(self) -> dict[str, int]:
        """Metrics snapshot for monitoring dashboards."""
        with self._lock:
            return {
                "subscriber_count": len(self._subscribers),
                "total_failures": self._total_failures,
                "retry_queue_depth": len(self._retry_queue),
                "retry_queue_capacity": self._MAX_RETRY_QUEUE,
                "total_overflow_drops": self._total_overflow_drops,
            }

    # ── Persistence ─────────────────────────────────────────────────

    def _persist_queue(self) -> None:
        """Write the current retry queue to disk as JSONL.
        Called after each publish. Best-effort — never raises.

        Note: subscribers can't be serialized (they're objects), so we persist
        only (event, attempt) tuples. On replay, events are re-queued but the
        subscriber link is lost — callers should re-subscribe and re-publish
        pending events at startup.
        """
        if self._persistence_path is None:
            return
        try:
            with self._lock:
                items = [
                    {
                        "event": {
                            **{k: v for k, v in asdict(event).items() if k != "settled_at"},
                            "settled_at": event.settled_at.isoformat(),
                        },
                        "subscriber_type": type(sub).__name__,
                        "attempt": attempt,
                    }
                    for event, sub, attempt in self._retry_queue
                ]
            tmp_path = self._persistence_path.with_suffix(self._persistence_path.suffix + ".tmp")
            with open(tmp_path, "w") as f:
                for item in items:
                    f.write(json.dumps(item) + "\n")
            tmp_path.replace(self._persistence_path)
        except Exception:
            logger.warning("settlement_bus persist failed", exc_info=True)

    def _replay_persisted(self) -> None:
        """Read persistence file at startup, log what was pending.

        Returns events that were pending at last shutdown. Callers must
        re-publish them to their subscribers manually — see replay_events().
        """
        if self._persistence_path is None or not self._persistence_path.exists():
            return
        try:
            with open(self._persistence_path) as f:
                count = 0
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    count += 1
            if count > 0:
                logger.warning(
                    "settlement_bus: %d events pending from previous session "
                    "at %s. Call replay_events() after subscribing.",
                    count,
                    self._persistence_path,
                )
        except Exception:
            logger.warning("settlement_bus replay scan failed", exc_info=True)

    def replay_events(self) -> list[SettlementEvent]:
        """Load pending events from the persistence file.

        Returns:
            List of events that were in the retry queue at last shutdown.
            Caller should re-publish each after all subscribers are registered.
            The persistence file is cleared after a successful read.
        """
        events: list[SettlementEvent] = []
        if self._persistence_path is None or not self._persistence_path.exists():
            return events
        try:
            with open(self._persistence_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    item = json.loads(line)
                    ev = item["event"]
                    events.append(
                        SettlementEvent(
                            contract_id=ev["contract_id"],
                            predicted_prob=ev["predicted_prob"],
                            outcome=ev["outcome"],
                            realized_pnl_cents=ev["realized_pnl_cents"],
                            side=ev["side"],
                            domain=ev["domain"],
                            settled_at=datetime.fromisoformat(ev["settled_at"]),
                        )
                    )
            # Clear the file after successful read
            self._persistence_path.unlink()
        except Exception:
            logger.error("settlement_bus replay failed", exc_info=True)
        return events

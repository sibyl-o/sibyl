"""Scoped PG outbox/inbox recovery; NOTIFY is deliberately not a receipt.

Repeated bounded-page scans avoid sequence/commit ordering gaps. The durable
journal deduplicates admitted events. No timestamp cut-off discards an outage.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from sibyl.learning.durable_settlement import DurableSettlementBus

logger = logging.getLogger(__name__)


class DurablePgRelay:
    POLL_SECONDS = 5.0

    def __init__(
        self,
        bus: DurableSettlementBus,
        connect: Callable[[], Any],
        producer_id: str,
        cache_callback: Callable[[str, str | None, dict, float], None] | None = None,
    ):
        self.bus = bus
        self.connect = connect
        self.producer_id = producer_id
        self.cache_callback = cache_callback
        self._conn: Any = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> None:
        """One recovery pass. Errors leave unacknowledged outbox/inbox work intact."""
        try:
            if self._conn is None:
                self._conn = self.connect()
                self._conn.autocommit = True
            import psycopg2.extras

            for key, channel, payload in self.bus.pending_publications():
                if self._stop.is_set():
                    return
                with self._conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO sibyl_events (event_key, delivery_scope, channel, "
                        "event_type, domain, payload, producer_id, delivery_targets) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON CONFLICT (event_key) DO NOTHING",
                        (
                            key,
                            self.bus.scope,
                            channel,
                            "settlement",
                            payload["domain"],
                            psycopg2.extras.Json(payload),
                            self.producer_id,
                            psycopg2.extras.Json(self.bus.publication_targets(key)),
                        ),
                    )
                # Autocommit completion is observed before local outbox acknowledgment.
                self.bus.acknowledge_publication(key)
            after = 0
            while not self._stop.is_set():
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT id, event_key, channel, payload, delivery_targets "
                        "FROM sibyl_events "
                        "WHERE delivery_scope=%s AND domain=ANY(%s) "
                        "AND channel IN ('settlement','measurement') AND event_key IS NOT NULL "
                        "AND id>%s ORDER BY id LIMIT 500",
                        (self.bus.scope, sorted(self.bus.domains), after),
                    )
                    rows = cur.fetchall()
                if not rows:
                    break
                for row_id, event_key, channel, payload, targets in rows:
                    after = row_id
                    try:
                        if (
                            not isinstance(targets, list)
                            or not targets
                            or any(
                                not isinstance(target, str) or not target.strip()
                                for target in targets
                            )
                        ):
                            raise ValueError("PG delivery requires explicit original targets")
                        if isinstance(payload, str):
                            import json

                            payload = json.loads(payload)
                        self.bus._validate_replay_event(payload)
                        event = self.bus._deserialize_event(payload)
                        # Canonical content identity must match the publisher key.
                        # Reject malformed metadata before admitting any side effects.
                        expected = self.bus.event_key(event, channel)
                        if event_key != expected:
                            logger.error("PG event identity mismatch id=%s; retained in PG", row_id)
                            continue
                        self.bus.admit(event, channel, remote=True, targets=targets)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        logger.error("incompatible scoped PG event id=%s; retained", row_id)

            # Cache snapshots are allowed across domains, but never dispatched
            # into settlement consumers. Preserve their ORIGINAL age on recovery.
            if self.cache_callback is not None:
                with self._conn.cursor() as cur:
                    cur.execute(
                        "SELECT DISTINCT ON (event_type, domain) event_type, domain, payload, "
                        "EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP-created_at)) "
                        "FROM sibyl_events WHERE channel='cross_domain' "
                        "AND created_at >= CURRENT_TIMESTAMP - INTERVAL '300 seconds' "
                        "ORDER BY event_type, domain, created_at DESC, id DESC"
                    )
                    snapshots = cur.fetchall()
                for event_type, domain, payload, age in snapshots:
                    if isinstance(payload, dict):
                        self.cache_callback(event_type, domain, payload, float(age))

        except Exception:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
            self._conn = None
            raise

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="settlement-pg-relay", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                logger.warning("scoped PG recovery failed; will retry", exc_info=True)
            self._stop.wait(self.POLL_SECONDS)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=15)
            if self._thread.is_alive():
                raise RuntimeError("PG recovery still running; journal remains owned")
        if self._conn is not None:
            self._conn.close()
            self._conn = None

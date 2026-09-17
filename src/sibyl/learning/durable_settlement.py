"""Single-owner, crash-durable settlement admission and targeted delivery.

A callback can repeat after a crash between its effect and its receipt. Consumers
must make effects idempotent; this journal does not promise exactly-once effects.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import sqlite3
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from sibyl.learning.settlement_bus import PublicationReceipt, SettlementBus, SettlementEvent
from sibyl.learning.settlement_delivery_context import SettlementDeliveryContext

logger = logging.getLogger(__name__)


class DurableSettlementBus(SettlementBus):
    """SQLite spool owned by one process; callbacks execute outside its SQL lock."""

    def __init__(self, path: Path, *, scope: str, domains: list[str], publish_pg: bool = False):
        super().__init__()
        if not scope or not domains:
            raise ValueError("delivery scope and domains must be explicit")
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.journal_path = path
        self.scope = scope
        self.domains = frozenset(domains)
        self.publish_pg = publish_pg
        self._owner = path.with_suffix(".lock").open("a")
        try:
            fcntl.flock(self._owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._owner.close()
            raise RuntimeError(f"delivery journal already owned: {path}") from exc
        self._sql_lock = threading.RLock()
        self._delivery_lock = threading.Lock()
        self._targets: dict[tuple[str, str], Any] = {}
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._worker: threading.Thread | None = None
        self._closed = False
        self._drain_after = 0
        try:
            self._sql = sqlite3.connect(path, check_same_thread=False)
            self._sql.execute("PRAGMA synchronous=FULL")
            self._sql.execute("PRAGMA journal_mode=WAL")
            self._sql.executescript("""
                CREATE TABLE IF NOT EXISTS metadata (scope TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS events (
                    event_key TEXT PRIMARY KEY, channel TEXT NOT NULL,
                    payload TEXT NOT NULL, pg_pending INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries (
                    event_key TEXT NOT NULL, channel TEXT NOT NULL, target TEXT NOT NULL,
                    done INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    error TEXT, PRIMARY KEY(event_key, channel, target));
            """)
            row = self._sql.execute("SELECT scope FROM metadata").fetchone()
            if row is not None and row[0] != scope:
                raise ValueError("delivery journal scope mismatch")
            if row is None:
                with self._sql:
                    self._sql.execute("INSERT INTO metadata VALUES (?)", (scope,))
        except BaseException:
            if hasattr(self, "_sql"):
                self._sql.close()
            self._owner.close()
            raise

    def subscribe(self, subscriber: Any, *, subscriber_id: str | None = None) -> None:
        self._register("settlement", subscriber, subscriber_id)

    def subscribe_measurement(self, subscriber: Any, *, subscriber_id: str | None = None) -> None:
        self._register("measurement", subscriber, subscriber_id)

    def _register(self, channel: str, subscriber: Any, subscriber_id: str | None) -> None:
        if not subscriber_id or not subscriber_id.strip():
            raise ValueError("durable subscribers require explicit subscriber_id")
        with self._sql_lock:
            key = (channel, subscriber_id)
            if key in self._targets:
                raise ValueError(f"duplicate subscriber_id: {subscriber_id}")
            if self._closed:
                raise RuntimeError("delivery journal closed")
            self._targets[key] = subscriber
            if channel == "settlement":
                self._subscribers.append(subscriber)
            else:
                self._measurement_subscribers.append(subscriber)

    @staticmethod
    def _payload(event: SettlementEvent) -> dict:
        payload = asdict(event)
        payload["settled_at"] = event.settled_at.isoformat()
        payload["opened_at"] = event.opened_at.isoformat() if event.opened_at else None
        SettlementBus._validate_replay_event(payload)
        return payload

    def event_key(self, event: SettlementEvent, channel: str) -> str:
        payload = self._payload(event)
        # A checkpoint replay has a new publication time. The prediction (or
        # legacy resolved-contract + open-time identity) is the durable unit.
        identity = [
            self.scope,
            channel,
            event.domain,
            event.contract_id,
            event.prediction_id,
            event.model_id,
            event.model_version,
            payload.get("opened_at"),
        ]
        return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()

    def admit(
        self,
        event: SettlementEvent,
        channel: str,
        *,
        remote: bool = False,
        targets: list[str] | None = None,
    ) -> PublicationReceipt:
        if channel not in ("settlement", "measurement"):
            raise ValueError("unsupported delivery channel")
        if event.domain not in self.domains:
            raise ValueError(f"event domain outside delivery scope: {event.domain}")
        payload = json.dumps(
            self._payload(event), sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        key = self.event_key(event, channel)
        with self._sql_lock:
            if self._closed or self._stop.is_set():
                raise RuntimeError("delivery journal stopped")
            target_ids = (
                targets
                if targets is not None
                else [target for ch, target in self._targets if ch == channel]
            )
            if not target_ids or any(not isinstance(t, str) or not t.strip() for t in target_ids):
                raise RuntimeError(f"no valid durable targets for {channel}")
            with self._sql:
                prior = self._sql.execute(
                    "SELECT payload FROM events WHERE event_key=?", (key,)
                ).fetchone()
                if prior is not None:
                    previous = json.loads(prior[0])
                    current = json.loads(payload)
                    if any(
                        previous.get(name) != current.get(name)
                        for name in (
                            "outcome",
                            "realized_pnl_cents",
                            "realized_value",
                            "weather_target",
                            "realized_source",
                        )
                    ):
                        raise ValueError("settlement identity conflict; original evidence retained")
                inserted = self._sql.execute(
                    "INSERT OR IGNORE INTO events VALUES (?, ?, ?, ?)",
                    (key, channel, payload, int(self.publish_pg and not remote)),
                ).rowcount
                if inserted:
                    self._sql.executemany(
                        "INSERT INTO deliveries(event_key, channel, target) VALUES (?, ?, ?)",
                        [(key, channel, target) for target in dict.fromkeys(target_ids)],
                    )
        self._wake.set()
        return PublicationReceipt(key)

    @property
    def durable_delivery(self) -> bool:
        return True

    def publish(self, event: SettlementEvent) -> PublicationReceipt:
        return self.admit(event, "settlement")

    def publish_measurement(self, event: SettlementEvent) -> PublicationReceipt:
        return self.admit(event, "measurement")

    def replay_pending(self) -> None:
        # Single drainer across worker, explicit replay and reentrant callbacks.
        if not self._delivery_lock.acquire(blocking=False):
            return
        try:
            with self._sql_lock:
                rows = self._sql.execute(
                    """
                    SELECT d.rowid, d.event_key, d.channel, d.target, e.payload FROM deliveries d
                    JOIN events e USING(event_key) WHERE d.done=0 AND d.rowid>?
                    ORDER BY d.rowid LIMIT 1000
                """,
                    (self._drain_after,),
                ).fetchall()
                self._drain_after = rows[-1][0] if len(rows) == 1000 else 0
            blocked: set[str] = set()
            for row_id, key, channel, target, payload in rows:
                if self._stop.is_set():
                    return
                # Registration order preserves ledger-before-scoreboard, including
                # retries. A failed target blocks later targets of THIS event only.
                if key in blocked:
                    continue
                with self._sql_lock:
                    earlier = self._sql.execute(
                        "SELECT 1 FROM deliveries WHERE event_key=? AND done=0 AND rowid<? LIMIT 1",
                        (key, row_id),
                    ).fetchone()
                    sub = self._targets.get((channel, target))
                if earlier is not None:
                    continue
                if sub is None:
                    blocked.add(key)
                    continue
                try:
                    value = json.loads(payload)
                    self._validate_replay_event(value)
                    event = self._deserialize_event(value)
                    contextual = getattr(sub, "on_settlement_delivery", None)
                    if contextual is not None:
                        # Use the original admitted row, not a recomputed identity
                        # or a current registry lookup. Generation remains unknown.
                        canonical = json.dumps(
                            value, sort_keys=True, separators=(",", ":"), allow_nan=False
                        )
                        context = SettlementDeliveryContext(
                            scope=self.scope,
                            event_key=key,
                            channel=channel,
                            target_id=target,
                            payload_digest=hashlib.sha256(canonical.encode()).hexdigest(),
                            producer_model_id=event.model_id,
                            producer_model_version=event.model_version,
                        )
                        if contextual(event, context) is not True:
                            raise RuntimeError("consumer did not acknowledge completion")
                    else:
                        callback = getattr(sub, "on_settlement_durable", None)
                        if callback is None:
                            callback = sub.on_settlement
                        if callback(event) is False:
                            raise RuntimeError("consumer did not acknowledge completion")
                except Exception as exc:
                    blocked.add(key)
                    with self._sql_lock, self._sql:
                        self._sql.execute(
                            """UPDATE deliveries SET attempts=attempts+1, error=?
                            WHERE event_key=? AND channel=? AND target=?""",
                            (type(exc).__name__, key, channel, target),
                        )
                    logger.warning("durable delivery pending target=%s event=%s", target, key)
                else:
                    with self._sql_lock, self._sql:
                        self._sql.execute(
                            """UPDATE deliveries SET done=1, error=NULL
                            WHERE event_key=? AND channel=? AND target=?""",
                            (key, channel, target),
                        )
        finally:
            self._delivery_lock.release()

    def pending_publications(self) -> list[tuple[str, str, dict]]:
        with self._sql_lock:
            rows = self._sql.execute(
                "SELECT event_key, channel, payload FROM events WHERE pg_pending=1 "
                "ORDER BY rowid LIMIT 1000"
            ).fetchall()
        return [(key, channel, json.loads(payload)) for key, channel, payload in rows]

    def publication_targets(self, key: str) -> list[str]:
        with self._sql_lock:
            return [
                row[0]
                for row in self._sql.execute(
                    "SELECT target FROM deliveries WHERE event_key=? ORDER BY rowid", (key,)
                ).fetchall()
            ]

    def acknowledge_publication(self, key: str) -> None:
        with self._sql_lock, self._sql:
            self._sql.execute("UPDATE events SET pg_pending=0 WHERE event_key=?", (key,))

    def start(self, loop: Any = None) -> None:
        with self._sql_lock:
            if self._stop.is_set():
                raise RuntimeError("delivery journal stopped")
            if self._worker is not None:
                return
            self._worker = threading.Thread(
                target=self._run, name="settlement-delivery", daemon=True
            )
            self._worker.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.replay_pending()
            except Exception:
                logger.exception("durable settlement recovery failed; journal retained")
            self._wake.wait(1.0)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=5)
            if worker.is_alive():
                raise RuntimeError("delivery callback still running; journal remains owned")
        if worker is threading.current_thread():
            raise RuntimeError("cannot close delivery journal from its callback")
        if not self._delivery_lock.acquire(blocking=False):
            raise RuntimeError("delivery callback still running; journal remains owned")
        try:
            with self._sql_lock:
                if not self._closed:
                    self._sql.close()
                    self._owner.close()
                    self._closed = True
        finally:
            self._delivery_lock.release()

    @property
    def subscriber_count(self) -> int:
        return sum(channel == "settlement" for channel, _ in self._targets)

    def stats(self) -> dict[str, int]:
        with self._sql_lock:
            pending = self._sql.execute("SELECT COUNT(*) FROM deliveries WHERE done=0").fetchone()[
                0
            ]
            outbox = self._sql.execute("SELECT COUNT(*) FROM events WHERE pg_pending=1").fetchone()[
                0
            ]
        return {
            **super().stats(),
            "durable_pending": pending,
            "outbox_pending": outbox,
            "subscriber_count": self.subscriber_count,
        }


class ForecastSettlementDelivery:
    """Durable measurement target that completes ledger backfill before scoring."""

    def __init__(self, ledger: Any):
        self.ledger = ledger

    def on_settlement(self, event: SettlementEvent) -> bool:
        return bool(self.ledger.on_measurement_settlement_durable(event))

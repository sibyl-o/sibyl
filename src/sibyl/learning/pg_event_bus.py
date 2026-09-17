"""PostgreSQL-backed event bus with LISTEN/NOTIFY.

Wraps the existing ``SettlementBus`` (composition) to add:
* **Persistence**: Events stored in ``sibyl_events`` table.
* **Cross-process delivery**: PG LISTEN/NOTIFY via a background thread.
* **Startup replay**: On start(), replays recent events from PG.
* **Cross-domain cache**: Push-updated signal cache for
  ``CrossDomainSignalProvider`` overlay.

Graceful degradation: when PG is unavailable, behaves identically to
the original in-memory ``SettlementBus``.

Production guarantees (locked by tests in ``test_pg_event_bus.py``):

* **Local delivery is at-least-once**: ``publish()`` always invokes
  the in-memory bus before attempting PG persist, so subscribers
  receive every event even when PG is down. The trade-off is that
  local subscribers are *not* deduplicated against the eventual PG
  replay — subscribers with idempotent settlement handlers (the
  default for online learning) are unaffected; subscribers that
  count events should dedupe by ``contract_id + settled_at``.
* **Order preservation per producer**: ``publish()`` is sequential
  inside one process, and ``replay_since()`` orders by ``id ASC``
  so cross-process replay sees origination order. Strict ordering
  across producers is NOT guaranteed (PG ``id`` is monotone within
  a session but interleaving between concurrent inserters is
  determined by transaction commit order, not application call order).
* **Reconnect-on-failure**: a failed ``_persist_event`` flips
  ``_pg_available`` to False and spawns a daemon reconnect thread
  that retries every 30s until ``_try_connect()`` succeeds — but only
  when the failing connection is still the published one (a superseded
  connection's late failure must not clobber a fresh reconnect).
  ``stop()`` is TERMINAL and idempotent: it sets ``_stop_event`` (the
  backoff is ``Event.wait(30)``, not ``time.sleep(30)``, so the daemon
  wakes immediately — no ≤30s zombie window, #1815) and then briefly
  joins the daemon, so a returned ``stop()`` means a quiesced bus. A
  reconnect that races ``stop()`` and wins the connect rolls itself
  back instead of resurrecting the bus. The MID-FLIGHT interleave is
  serialized too (#1823): ``_try_connect`` connects into locals and
  publishes under ``_lifecycle_lock`` only while ``_stop_event`` is
  clear (a stopped bus closes the fresh connection instead), and
  ``_schedule_reconnect``'s stopped-check + alive-check + spawn are
  atomic under the same lock, so racing persist failures cannot
  double-spawn the daemon.
* **Stale tolerance**: cross-domain cache entries default to a 300s
  freshness window in ``get_cached_signal``; consumers that need a
  tighter window pass ``max_age_seconds`` explicitly.
"""

from __future__ import annotations

import json
import logging
import os
import select
import socket
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from sibyl.learning.settlement_bus import (
    MarkToMarketEvent,
    MtmSubscriber,
    SettlementBus,
    SettlementEvent,
    SettlementSubscriber,
    coerce_quantity,
)

logger = logging.getLogger(__name__)


class PgEventBus:
    """PostgreSQL-backed event bus with in-memory fallback.

    Drop-in replacement for ``SettlementBus``. Adds persistence,
    cross-process delivery via LISTEN/NOTIFY, and a cross-domain
    signal cache.
    """

    def __init__(
        self,
        dsn: str = "",
        password: str = "",
        *,
        enable_pg: bool = True,
        producer_id: str | None = None,
        replay_hours: int = 24,
        persistence_path: str | Path | None = None,
        durable_path: str | Path | None = None,
        delivery_scope: str = "",
        domain_scope: list[str] | None = None,
    ) -> None:
        # Path is forwarded to the wrapped SettlementBus so the retry
        # queue survives restarts (May 2 audit P1.7).
        self._local_bus: Any = SettlementBus(persistence_path=persistence_path)
        self._durable = durable_path is not None
        self._relay: Any = None
        if durable_path is not None:
            from sibyl.learning.durable_settlement import DurableSettlementBus

            self._local_bus = DurableSettlementBus(
                Path(durable_path),
                scope=delivery_scope,
                domains=domain_scope or [],
                publish_pg=enable_pg,
            )
        self._dsn = dsn
        self._password = password
        self._producer_id = producer_id or f"{socket.gethostname()}:{os.getpid()}"
        self._replay_hours = replay_hours

        self._pg_available = False
        self._publisher_conn: Any = None
        self._reader_conn: Any = None  # Dedicated connection for listener thread reads
        self._listener: _PgListener | None = None
        self._reconnect_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        # Serializes connection publication (_try_connect phase 2), teardown
        # snapshotting (stop()) and reconnect spawning (_schedule_reconnect).
        # NEVER held across blocking I/O — psycopg2.connect, every
        # conn.close() and listener.stop() all run outside it (#1823 +
        # panel round: stop() snapshots-and-nulls under the lock, then
        # tears down the locals after release).
        self._lifecycle_lock = threading.Lock()

        # Cross-domain signal cache: {(event_type, domain): (timestamp, payload)}
        self._cross_domain_cache: dict[tuple[str, str | None], tuple[float, dict]] = {}
        self._cache_lock = threading.Lock()

        if enable_pg:
            self._try_connect()
            if self._durable:
                from sibyl.learning.durable_pg_relay import DurablePgRelay

                def connect_relay() -> Any:
                    import psycopg2

                    return psycopg2.connect(
                        self._dsn or self._default_dsn(),
                        password=self._password or self._env_password(),
                        options="-c statement_timeout=10000",
                    )

                self._relay = DurablePgRelay(
                    self._local_bus,
                    connect_relay,
                    self._producer_id,
                    cache_callback=self._receive_cache_snapshot,
                )

    def _try_connect(self) -> bool:
        """Connect to PG and publish the connection — two-phase (#1823).

        Phase 1 connects into LOCALS (never under ``_lifecycle_lock`` —
        ``psycopg2.connect`` blocks up to its connect_timeout and holding
        the lock here would stall ``stop()`` for that long). Phase 2
        publishes to ``_publisher_conn``/``_pg_available`` under the lock,
        only if ``_stop_event`` is still clear; if ``stop()`` landed
        mid-connect, the fresh connection is closed and never published.
        """
        # stop() is terminal — don't even open a socket on a dead bus.
        if self._stop_event.is_set():
            return False
        conn: Any = None
        try:
            import psycopg2

            dsn = self._dsn or self._default_dsn()
            # When constructed without an explicit password (the common
            # production path: `PgEventBus()` from systemd-run code),
            # fall back to the same DB_PASSWORD env var that
            # ``SibylDatabase`` uses. Without this, every Tuesday's
            # Festina run silently degraded to in-memory-only event
            # delivery — the ``except Exception`` below swallowed the
            # auth error.
            password = self._password or self._env_password()
            conn = psycopg2.connect(dsn, password=password)
            conn.autocommit = True
        except Exception as exc:
            logger.warning("PgEventBus: PG unavailable, running in-memory only: %s", exc)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            with self._lifecycle_lock:
                self._pg_available = False
            return False
        # Phase 2 — publish under the lifecycle lock. stop() sets
        # _stop_event BEFORE taking this lock, so a publisher acquiring
        # the lock after stop() began always observes the event and
        # refuses; one that published before stop()'s teardown got the
        # lock has its connection snapshotted by that teardown (same
        # lock) and closed after it releases. A connection this publish
        # DISPLACES (a reconnect landing while a half-dead conn is still
        # installed) is swapped out under the lock and closed after
        # release — never silently leaked (#1823 panel round). The log
        # call sits outside the locked section too: nothing in it needs
        # the lock, and logging handlers can block.
        published = False
        displaced: Any = None
        with self._lifecycle_lock:
            if not self._stop_event.is_set():
                displaced, self._publisher_conn = self._publisher_conn, conn
                # Cache the resolved password so listener/reader connections
                # opened later in start() use the same credential.
                if not self._password:
                    self._password = password
                self._pg_available = True
                published = True
        if published:
            if displaced is not None:
                try:
                    displaced.close()
                except Exception:
                    pass
            logger.info("PgEventBus: connected to PG")
            return True
        # stop() won the race mid-connect: the bus is dead — close the
        # fresh connection (outside the lock; close touches the socket).
        try:
            conn.close()
        except Exception:
            pass
        logger.info("PgEventBus: connect finished after stop(); connection discarded")
        return False

    @staticmethod
    def _default_dsn() -> str:
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig.from_env()
        return (
            f"host={cfg.host} port={cfg.port} dbname={cfg.dbname}"
            f" user={cfg.user} connect_timeout=10"
        )

    @staticmethod
    def _env_password() -> str:
        from sibyl.db import SibylDatabaseConfig

        return SibylDatabaseConfig.from_env().password or ""

    # ── SettlementBus-compatible API ──────────────────────────────

    def subscribe(
        self, subscriber: SettlementSubscriber, *, subscriber_id: str | None = None
    ) -> None:
        """Register a local subscriber (identical to SettlementBus)."""
        self._local_bus.subscribe(subscriber, subscriber_id=subscriber_id)

    def subscribe_mtm(self, subscriber: MtmSubscriber) -> None:
        """Register a local mark-to-market subscriber (delegates to the wrapped
        bus). The MTM channel is local-only here — daily marks carry no
        cross-process anomaly semantics, so no PG fan-out is needed."""
        self._local_bus.subscribe_mtm(subscriber)

    def publish_mtm(self, event: MarkToMarketEvent) -> None:
        """Publish a daily mark-to-market event (delegates to the wrapped bus).

        Drop-in parity with ``SettlementBus.publish_mtm`` so the MTM channel
        works whether the trader runs on ``SettlementBus`` or ``PgEventBus``.
        """
        self._local_bus.publish_mtm(event)

    def subscribe_measurement(
        self, subscriber: SettlementSubscriber, *, subscriber_id: str | None = None
    ) -> None:
        """Register a local MEASUREMENT-channel subscriber (ADR-021 #52-weather),
        delegating to the wrapped bus. Local-only — the forecast-only outcomes are
        scored by the IN-PROCESS scoreboard + back-filled by the in-process ledger
        (which persists to PG itself), so no cross-process PG fan-out is needed."""
        if self._durable:
            self._local_bus.subscribe_measurement(subscriber, subscriber_id=subscriber_id)
        else:
            self._local_bus.subscribe_measurement(subscriber)

    def publish_measurement(self, event: SettlementEvent) -> Any:
        """Publish a forecast-only outcome on the MEASUREMENT channel (delegates to the
        wrapped bus). Drop-in parity with ``SettlementBus.publish_measurement`` so the
        channel works whether the trader runs on ``SettlementBus`` or ``PgEventBus`` —
        critical: without this, the factory's ``subscribe_measurement`` call would raise
        and the channel would be silently unwired in production (PgEventBus is the gmk
        bus). Local-only (no sibyl_events INSERT / NOTIFY): the measurement subscribers
        are in-process and the back-fill already lands in PG."""
        return self._local_bus.publish_measurement(event)

    def publish(self, event: SettlementEvent) -> Any:
        """Publish settlement event: local delivery + PG INSERT."""
        if self._durable:
            return self._local_bus.publish(event)
        self._local_bus.publish(event)
        self._persist_event(
            "settlement",
            "settlement",
            event.domain,
            _serialize_settlement(event),
        )

    def publish_cross_domain(
        self,
        event_type: str,
        domain: str,
        payload: dict,
    ) -> None:
        """Publish a cross-domain signal snapshot to PG."""
        self._persist_event("cross_domain", event_type, domain, payload)
        # Also update local cache immediately
        with self._cache_lock:
            self._cross_domain_cache[(event_type, domain)] = (time.monotonic(), payload)

    def publish_kill_switch(
        self,
        *,
        reason: str,
        value: float,
        threshold: float,
        equity_at_trigger_cents: int,
        peak_equity_cents: int,
        positions_open: int = 0,
        orders_open: int = 0,
        domain: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Persist a kill-switch trip to ``sibyl_events``.

        Closes audit R-P0-1 / postmortem P1 §7. The dashboard's
        ``/api/portal/risk-gates`` panel reads the audit JSONL for
        ``RISK_CHECK`` rows (see ``AuditTrail.log_kill_switch`` for the
        companion write that flips the panel). This method handles the
        cross-process observability half: subscribers and replayers of
        the PG event bus see kill-switch trips on ``channel="kill_switch"``.

        The 2026-05-13 outage's "halt with reason=null" black hole was
        the direct consequence of neither persistence path being wired —
        a trip happened in the destructor and nothing landed anywhere
        queryable. With both this method and ``log_kill_switch`` called
        from ``KillSwitch._trigger``, the same trip would have left
        evidence in two stores.
        """
        payload: dict[str, Any] = {
            "reason": reason,
            "value": value,
            "threshold": threshold,
            "equity_at_trigger_cents": equity_at_trigger_cents,
            "peak_equity_cents": peak_equity_cents,
            "positions_open": positions_open,
            "orders_open": orders_open,
        }
        if trace_id:
            payload["trace_id"] = trace_id
        self._persist_event("kill_switch", "trip", domain, payload)

    def publish_risk_breach(
        self,
        *,
        gate: str,
        layer: str,
        reason: str,
        contract_id: str | None = None,
        value: float | None = None,
        threshold: float | None = None,
        domain: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        """Persist a non-killswitch risk-gate trip to ``sibyl_events``.

        Closes audit R-RISK-1. The kill-switch trip already lands here via
        :meth:`publish_kill_switch`; the lower-tier gates (PositionLimits,
        CVaRGate) silently rejected signals with no cross-process trace.
        Subscribers + replayers see these on ``channel="risk_breach"`` with
        an ``event_type`` of the gate name (``position_limits``, ``cvar``).

        Operator value: when "why didn't this contract fill?" needs an
        answer in journald or the dashboard, the audit trail now points
        at the specific gate + layer instead of the operator having to
        cross-reference signal IDs against trader logs.

        Best-effort: any DB write failure is swallowed by ``_persist_event``
        so a degraded PG can't break the trade-decision hot path.
        """
        payload: dict[str, Any] = {
            "gate": gate,
            "layer": layer,
            "reason": reason,
        }
        if contract_id is not None:
            payload["contract_id"] = contract_id
        if value is not None:
            payload["value"] = value
        if threshold is not None:
            payload["threshold"] = threshold
        if trace_id:
            payload["trace_id"] = trace_id
        self._persist_event("risk_breach", gate, domain, payload)

    def publish_anomaly(
        self,
        *,
        anomaly_type: str,
        payload: dict[str, Any],
        domain: str | None = None,
    ) -> None:
        """Persist a non-risk anomaly event to ``sibyl_events``.

        Mirrors ``AnomalyToTicketSubscriber.handle()`` calls. Until now
        the in-process subscriber was the only path — if the subscriber
        wasn't attached (silent default in many code paths) the anomaly
        was lost. Persisting to ``sibyl_events`` makes drift /
        regime_change / alpha_decay first-class citizens alongside
        settlement + kill_switch + risk_breach, with the same
        LISTEN/NOTIFY replay properties.

        Subscribers + replayers see these on ``channel="anomaly"`` with
        an ``event_type`` of the anomaly kind (``drift_detected``,
        ``regime_change``, ``alpha_decay``).

        Best-effort: any DB write failure is swallowed by
        ``_persist_event`` so a degraded PG can't break the publisher
        hot path. Closes W3 of the 2026-05-18 roadmap.
        """
        self._persist_event("anomaly", anomaly_type, domain, payload)

    def publish_data_quality_halt(
        self,
        *,
        domain: str,
        env: str,
        event_type: str,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Persist a data-quality halt toggle to ``sibyl_events``.

        ``event_type`` is ``halt_started`` or ``halt_cleared``. The file-based halt
        (``sibyl.risk.data_quality_halt``) records only current state; publishing
        toggles here gives the Phase-2 promotion gate a QUERYABLE halt-period history,
        so it can refuse to confirm a challenger whose live-settled evaluation window
        overlapped a halt (degraded-data evidence taints the comparison).

        Subscribers + replayers see these on ``channel="data_quality"``. The ``env``
        (paper/live) rides in the payload since ``sibyl_events`` is keyed on domain,
        not env. Best-effort: any DB write failure is swallowed by ``_persist_event``.
        """
        payload: dict[str, Any] = {"env": env, **(extra or {})}
        self._persist_event("data_quality", event_type, domain, payload)

    @property
    def durable_delivery(self) -> bool:
        return self._durable

    def replay_pending(self) -> None:
        self._local_bus.replay_pending()

    def stats(self) -> dict[str, int]:
        return cast(dict[str, int], self._local_bus.stats())

    # ── Cross-domain cache ────────────────────────────────────────

    def _receive_cache_snapshot(
        self,
        event_type: str,
        domain: str | None,
        payload: dict,
        age: float,
    ) -> None:
        """Recover a cache-only PG snapshot without refreshing stale data's age."""
        if not 0 <= age <= 300:
            return
        timestamp = time.monotonic() - age
        with self._cache_lock:
            current = self._cross_domain_cache.get((event_type, domain))
            if current is None or timestamp > current[0]:
                self._cross_domain_cache[(event_type, domain)] = (timestamp, payload)

    def get_cached_signal(
        self,
        event_type: str,
        domain: str | None = None,
        max_age_seconds: float = 300.0,
    ) -> dict | None:
        """Get the latest cross-domain signal from cache.

        Returns None if not cached or stale (> max_age_seconds old).
        """
        key = (event_type, domain)
        entry = self._cross_domain_cache.get(key)
        if entry is None:
            return None
        ts, payload = entry
        if (time.monotonic() - ts) > max_age_seconds:
            return None
        return payload

    # ── Lifecycle ─────────────────────────────────────────────────

    def start(self, loop: Any = None) -> None:
        """Start the LISTEN thread and replay recent events.

        Args:
            loop: asyncio event loop for thread-safe callbacks (optional).
        """
        if self._durable:
            self._local_bus.start(loop)
            if self._relay is not None:
                self._relay.start()
            return
        if not self._pg_available:
            return

        self._start_listener(loop)
        self._replay_recent()

    def stop(self) -> None:
        """Stop listener + reconnect threads and close connections.

        Terminal and idempotent. Joins the reconnect daemon (it wakes from
        ``Event.wait`` instantly) so callers get a quiesced bus — except
        when called FROM that daemon (the connect-vs-stop rollback path),
        which would be a self-join.

        Lock-ordering invariant (#1823): ``_stop_event.set()`` happens
        strictly BEFORE this method takes ``_lifecycle_lock``, and
        ``_try_connect`` re-checks the event under that same lock before
        publishing. A mid-flight connect therefore has exactly two
        outcomes: (a) it took the lock first, while the event was still
        clear — its published connection is snapshotted-and-nulled by the
        locked teardown below and closed once the lock is released; or
        (b) it takes the lock after the event is set — it refuses to
        publish and closes its local connection itself. No interleave
        lets a connection survive ``stop()``, and no torn
        close-then-reassign exists, because publish and the
        snapshot-and-null are each atomic under the lock. The daemon join
        deliberately happens OUTSIDE the lock: the daemon's own
        ``_try_connect`` must be able to take the lock to observe the
        stop and roll back — with ``join(timeout=2.0)`` holding it would
        not be a true deadlock, but it WOULD be a guaranteed 2s stall
        that times out the join and skips the rollback.

        Blocking teardown runs OUTSIDE the lock too (#1823 panel round):
        under the lock this method only snapshots the listener/connections
        into locals and nulls the fields; ``listener.stop()`` and the
        ``close()`` calls — all potentially-blocking socket I/O — happen
        after release. The re-entry hazard is real: ``_PgListener.run``
        invokes ``_on_notify`` on its own thread, ``_on_notify`` publishes
        into the local bus whose subscribers run synchronously and may
        publish derived events, and a failed ``_persist_event`` there
        reaches ``_schedule_reconnect``, which takes this lock — holding
        it across a stalled close would stall that entire path for the
        close's duration.
        """
        if self._durable:
            if self._relay is not None:
                self._relay.stop()
            self._local_bus.stop()
        self._stop_event.set()
        # Snapshot the daemon under the lock so a spawn racing this stop()
        # is either observed here (and joined below) or refused inside
        # _schedule_reconnect's locked stopped-check.
        with self._lifecycle_lock:
            thread = self._reconnect_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lifecycle_lock:
            thread = self._reconnect_thread
            if thread is not None and (
                thread is threading.current_thread() or not thread.is_alive()
            ):
                self._reconnect_thread = None
            # Snapshot-and-null ONLY — every blocking call happens after
            # the lock is released (see docstring, #1823 panel round).
            listener, self._listener = self._listener, None
            reader, self._reader_conn = self._reader_conn, None
            publisher, self._publisher_conn = self._publisher_conn, None
            self._pg_available = False
        if listener is not None:
            listener.stop()
        for conn in (reader, publisher):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    # ── Properties ────────────────────────────────────────────────

    @property
    def subscriber_count(self) -> int:
        return cast(int, self._local_bus.subscriber_count)

    @property
    def total_failures(self) -> int:
        return cast(int, self._local_bus.total_failures)

    @property
    def pg_available(self) -> bool:
        return self._pg_available

    # ── Replay ────────────────────────────────────────────────────

    def replay_since(
        self,
        since: datetime,
        channel: str = "settlement",
    ) -> list[SettlementEvent]:
        """Replay persisted events since a timestamp."""
        if not self._pg_available:
            return []
        try:
            with self._publisher_conn.cursor() as cur:
                cur.execute(
                    "SELECT payload, domain FROM sibyl_events "
                    "WHERE channel = %s AND created_at >= %s "
                    "ORDER BY id ASC",
                    (channel, since),
                )
                events = []
                for row in cur.fetchall():
                    payload, domain = row
                    if isinstance(payload, str):
                        payload = json.loads(payload)
                    if channel == "settlement":
                        events.append(_deserialize_settlement(payload))
                return events
        except Exception:
            logger.warning("PgEventBus: replay failed", exc_info=True)
            return []

    # Maximum events to replay on startup to prevent mass re-updates
    # that can destabilize calibration after a long outage.
    _MAX_REPLAY_EVENTS = 200

    def _replay_recent(self) -> None:
        """Replay settlement events from last N hours to local subscribers.

        Capped at _MAX_REPLAY_EVENTS to prevent mass model re-updates
        on restart after a long outage.
        """
        since = datetime.now(UTC) - timedelta(hours=self._replay_hours)
        events = self.replay_since(since, "settlement")
        if len(events) > self._MAX_REPLAY_EVENTS:
            logger.warning(
                "PgEventBus: %d events to replay, capping at %d to prevent "
                "calibration destabilization",
                len(events),
                self._MAX_REPLAY_EVENTS,
            )
            events = events[-self._MAX_REPLAY_EVENTS :]  # Keep most recent
        for event in events:
            self._local_bus.publish(event)
        if events:
            logger.info("PgEventBus: replayed %d settlement events", len(events))

    # ── Internal ──────────────────────────────────────────────────

    def _persist_event(
        self,
        channel: str,
        event_type: str,
        domain: str | None,
        payload: dict,
    ) -> int | None:
        """INSERT into sibyl_events. Returns event id, or None if PG unavailable.

        The degrade path carries connection IDENTITY (#1823 panel round):
        the conn used for the failed execute is captured up front, and
        ``_pg_available`` flips False under ``_lifecycle_lock`` only if
        that conn is STILL the published one — a stale conn's late failure
        must not clobber the True a fresh reconnect just published (nor
        spawn a reconnect for a conn that is no longer current). The
        success hot path stays completely lock-free.
        """
        if not self._pg_available:
            return None
        conn = self._publisher_conn
        try:
            import psycopg2.extras

            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sibyl_events (channel, event_type, domain, payload, producer_id) "
                    "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                    (channel, event_type, domain, psycopg2.extras.Json(payload), self._producer_id),
                )
                row = cur.fetchone()
                return row[0] if row else None
        except Exception:
            with self._lifecycle_lock:
                is_current = self._publisher_conn is conn
                if is_current:
                    self._pg_available = False
            if is_current:
                logger.warning("PgEventBus: persist failed, degrading to in-memory")
                # Outside the lock — _schedule_reconnect takes it itself
                # (non-reentrant Lock).
                self._schedule_reconnect()
            else:
                logger.warning(
                    "PgEventBus: persist failed on a superseded connection; "
                    "current connection unaffected"
                )
            return None

    def _start_listener(self, loop: Any = None) -> None:
        """Start the background LISTEN thread."""
        try:
            import psycopg2

            dsn = self._dsn or self._default_dsn()
            listener_conn = psycopg2.connect(dsn, password=self._password)

            # Dedicated read-only connection for the listener thread's
            # _on_notify handler.  psycopg2 connections are NOT thread-safe,
            # so the listener must never touch _publisher_conn.
            self._reader_conn = psycopg2.connect(dsn, password=self._password)
            self._reader_conn.autocommit = True

            self._listener = _PgListener(
                conn=listener_conn,
                channels=["sibyl_settlement", "sibyl_cross_domain"],
                on_notify=self._on_notify,
                loop=loop,
                producer_id=self._producer_id,
            )
            self._listener.start()
        except Exception:
            logger.warning("PgEventBus: listener start failed", exc_info=True)

    def _on_notify(self, channel: str, payload_json: str) -> None:
        """Handle a PG NOTIFY — fetch full event and deliver locally."""
        try:
            meta = json.loads(payload_json)
            event_id = meta.get("id")
            event_type = meta.get("event_type")
            domain = meta.get("domain")

            # Fetch full payload using dedicated reader connection
            # (thread-safe: _reader_conn is only used from listener thread)
            reader = self._reader_conn
            if reader is None:
                return
            with reader.cursor() as cur:
                cur.execute(
                    "SELECT payload, producer_id FROM sibyl_events WHERE id = %s",
                    (event_id,),
                )
                row = cur.fetchone()
                if row is None:
                    return
                full_payload, producer = row
                if isinstance(full_payload, str):
                    full_payload = json.loads(full_payload)

            # Skip self-originated events (already delivered locally)
            if producer == self._producer_id:
                return

            if channel == "sibyl_settlement":
                event = _deserialize_settlement(full_payload)
                self._local_bus.publish(event)
            elif channel == "sibyl_cross_domain":
                self._cross_domain_cache[(event_type, domain)] = (
                    time.monotonic(),
                    full_payload,
                )
        except Exception:
            logger.warning("PgEventBus: notify handler error", exc_info=True)

    def _schedule_reconnect(self) -> None:
        """Spawn the 30s-backoff reconnect daemon (single-flight).

        The stopped-check, alive-check, thread assignment and start all
        run under ``_lifecycle_lock`` — two persist failures racing each
        other (or racing ``stop()``) can no longer double-spawn the
        daemon (#1823 TOCTOU).
        """

        def _attempt() -> None:
            # Event.wait(30) doubles as the backoff AND the stop signal:
            # it returns True the instant stop() sets the event (thread
            # exits immediately) and False on a 30s timeout (retry). The
            # old `time.sleep(30)` slept first and checked second, so a
            # stopped bus zombied ≤30s and a leaked one logged into
            # pytest's closed streams forever (#1815).
            while not self._stop_event.wait(30.0):
                if self._try_connect():
                    if self._stop_event.is_set():
                        # stop() landed AFTER _try_connect's locked publish
                        # (the event was still clear at the publish point).
                        # Re-run stop() (idempotent, self-join-guarded) to
                        # close what was just installed — never declare
                        # "reconnected" after shutdown. The mid-flight
                        # interleave itself is serialized inside
                        # _try_connect via _lifecycle_lock (#1823).
                        self.stop()
                        return
                    logger.info("PgEventBus: reconnected")
                    return

        with self._lifecycle_lock:
            if self._stop_event.is_set():
                # stop() is terminal — never spawn even a short-lived thread
                # on a dead bus (a persist failure racing stop() lands here).
                return
            if self._reconnect_thread is not None and self._reconnect_thread.is_alive():
                return

            # NOTE: the thread name below is load-bearing — tests/conftest.py's
            # autouse leak guard identifies leaked reconnect threads by exactly
            # this string.

            self._reconnect_thread = threading.Thread(
                target=_attempt,
                daemon=True,
                name="pg-event-reconnect",
            )
            self._reconnect_thread.start()


class _PgListener(threading.Thread):
    """Background thread that polls for NOTIFY and dispatches callbacks."""

    def __init__(
        self,
        conn: Any,
        channels: list[str],
        on_notify: Any,
        loop: Any = None,
        producer_id: str = "",
    ) -> None:
        super().__init__(daemon=True, name="pg-event-listener")
        self._conn = conn
        self._channels = channels
        self._on_notify = on_notify
        self._loop = loop
        self._producer_id = producer_id
        self._stop_event = threading.Event()

    def run(self) -> None:
        import psycopg2.extensions

        conn = self._conn
        conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
        cur = conn.cursor()
        for ch in self._channels:
            cur.execute(f"LISTEN {ch};")

        while not self._stop_event.is_set():
            try:
                if select.select([conn], [], [], 1.0) != ([], [], []):
                    conn.poll()
                    while conn.notifies:
                        notify = conn.notifies.pop(0)
                        if self._loop is not None:
                            self._loop.call_soon_threadsafe(
                                self._on_notify,
                                notify.channel,
                                notify.payload,
                            )
                        else:
                            self._on_notify(notify.channel, notify.payload)
            except Exception:
                if not self._stop_event.is_set():
                    logger.warning("PgListener: error in poll loop", exc_info=True)
                    time.sleep(1)

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._conn.close()
        except Exception:
            pass


# ── Serialization helpers ─────────────────────────────────────────


def _serialize_settlement(event: SettlementEvent) -> dict:
    """Convert SettlementEvent to a JSON-safe dict.

    ``trace_id`` is included only when present (None is dropped) so the
    PG payload column stays compact and legacy events without trace IDs
    look unchanged in queries that haven't been updated for the field.
    Audit R-P1-1 / 2026-05-13 cross-process traceability.
    """
    payload = {
        "contract_id": event.contract_id,
        "predicted_prob": event.predicted_prob,
        "outcome": event.outcome,
        "realized_pnl_cents": event.realized_pnl_cents,
        "side": event.side,
        "domain": event.domain,
        "settled_at": event.settled_at.isoformat()
        if isinstance(event.settled_at, datetime)
        else str(event.settled_at),
    }
    if event.trace_id:
        payload["trace_id"] = event.trace_id
    # Only persist side_known when False — the common case (True) is the
    # default, so legacy rows and side-known events stay compact (MEDIUM-3).
    if not event.side_known:
        payload["side_known"] = False
    # Scalar-bracket geometry — MUST round-trip cross-process or the bracket
    # remediation is silently undone on gmk (PgEventBus is the live bus there;
    # tournament/anomaly subscribers run in separate processes). Dropped when
    # None so threshold events stay compact.
    if event.strike_type is not None:
        payload["strike_type"] = event.strike_type
    if event.floor_strike is not None:
        payload["floor_strike"] = event.floor_strike
    if event.cap_strike is not None:
        payload["cap_strike"] = event.cap_strike
    # ADR-021 P1-1 provenance spine — MUST round-trip cross-process or the
    # alpha_event_ledger settlement join silently loses model identity (the
    # documented strike_type trap). Dropped when None so legacy/binary events
    # stay compact. ``opened_at`` is a datetime → isoformat like settled_at.
    if event.prediction_id is not None:
        payload["prediction_id"] = event.prediction_id
    if event.model_id is not None:
        payload["model_id"] = event.model_id
    if event.model_version is not None:
        payload["model_version"] = event.model_version
    if event.opened_at is not None:
        payload["opened_at"] = (
            event.opened_at.isoformat()
            if isinstance(event.opened_at, datetime)
            else str(event.opened_at)
        )
    if event.entry_price_cents is not None:
        payload["entry_price_cents"] = event.entry_price_cents
    if event.edge_cents is not None:
        payload["edge_cents"] = event.edge_cents
    if event.regime_id is not None:
        payload["regime_id"] = event.regime_id
    if event.cost_cents is not None:
        payload["cost_cents"] = event.cost_cents
    # ADR-021 #52-weather (DECISION 1): the true realized scalar (e.g. NWS high temp).
    # MUST round-trip cross-process or the weather CRPS scorer silently falls back to
    # the (ladder-density-dependent) boundary on gmk (the strike_type trap). Dropped
    # when None so non-weather events stay compact.
    if event.realized_value is not None:
        payload["realized_value"] = event.realized_value
    # WS-3: the fee input (contracts filled). Same round-trip trap — dropped when
    # None so forecast/record-only events stay compact.
    if event.quantity is not None:
        payload["quantity"] = event.quantity
    if event.weather_target is not None:
        payload["weather_target"] = event.weather_target
    if event.realized_source is not None:
        payload["realized_source"] = event.realized_source
    return payload


def _deserialize_settlement(payload: dict) -> SettlementEvent:
    """Convert a JSON dict back to a SettlementEvent.

    Legacy rows (written before R-P1-1 landed) lack ``trace_id`` —
    ``payload.get("trace_id")`` returns None which matches the
    dataclass default. No migration needed.
    """
    settled_at = payload["settled_at"]
    if isinstance(settled_at, str):
        try:
            settled_at = datetime.fromisoformat(settled_at)
        except (ValueError, TypeError):
            settled_at = datetime.now(UTC)
    return SettlementEvent(
        contract_id=payload["contract_id"],
        predicted_prob=payload["predicted_prob"],
        outcome=payload["outcome"],
        realized_pnl_cents=payload["realized_pnl_cents"],
        side=payload["side"],
        domain=payload["domain"],
        settled_at=settled_at,
        trace_id=payload.get("trace_id"),
        # Absent in legacy/side-known rows → defaults True (MEDIUM-3).
        side_known=payload.get("side_known", True),
        strike_type=payload.get("strike_type"),
        floor_strike=payload.get("floor_strike"),
        cap_strike=payload.get("cap_strike"),
        # ADR-021 provenance spine — absent in legacy rows → None (matches the
        # dataclass defaults; no migration needed). ``opened_at`` parsed back
        # from isoformat.
        prediction_id=payload.get("prediction_id"),
        model_id=payload.get("model_id"),
        model_version=payload.get("model_version"),
        opened_at=_parse_dt(payload.get("opened_at")),
        entry_price_cents=payload.get("entry_price_cents"),
        edge_cents=payload.get("edge_cents"),
        regime_id=payload.get("regime_id"),
        cost_cents=payload.get("cost_cents"),
        # ADR-021 #52-weather: absent in legacy/non-weather rows → None (dataclass default).
        realized_value=payload.get("realized_value"),
        weather_target=payload.get("weather_target"),
        realized_source=payload.get("realized_source"),
        # WS-3: absent in legacy rows → None; corrupt store bytes coerced to
        # None (panel backfill: the durable path must match the live guard).
        quantity=coerce_quantity(payload.get("quantity")),
    )


def _parse_dt(value: Any) -> datetime | None:
    """Parse an ISO datetime string back to a datetime, tolerating None/bad data."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None


# ── Module-level singleton accessor (W3 of 2026-05-18) ─────────────────────
# Drift / regime / alpha-decay publishers need to mirror to PgEventBus
# without each caller constructing its own (the bus owns a long-lived PG
# connection + listener thread). Mirrors the pattern in
# ``anomaly_to_ticket.py`` where ``set_subscriber`` is called once at
# process start by the orchestrator. Returns None when unattached;
# publishers must handle the None case (the subscriber path already
# tolerates a missing subscriber the same way).

_EVENT_BUS: PgEventBus | None = None


def get_pg_event_bus() -> PgEventBus | None:
    """Return the process-local PgEventBus singleton, or None if unattached."""
    return _EVENT_BUS


def set_pg_event_bus(bus: PgEventBus | None) -> None:
    """Attach a PgEventBus instance for use by anomaly publishers."""
    global _EVENT_BUS
    _EVENT_BUS = bus


def reset_pg_event_bus() -> None:
    """Detach the singleton (test cleanup)."""
    global _EVENT_BUS
    _EVENT_BUS = None

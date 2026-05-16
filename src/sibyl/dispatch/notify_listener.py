"""Cross-process dispatch_tasks fan-out via PG LISTEN/NOTIFY.

Companion to migration 019 ``trg_dispatch_tasks_notify``. The dashboard
process spins up a :class:`DispatchTasksListener` at startup, which
opens a dedicated PG connection, ``LISTEN``s on
``dispatch_tasks_changed``, and forwards each notification to an
in-process callback (the portal's ``LiveEventBus.publish_sync``) so
browser tabs see worker-driven status changes in real time.

This is a direct port of :mod:`sibyl.chat_ops.notify_listener` —
different channel name + event envelope shape, same defensive plumbing.
"""

from __future__ import annotations

import json
import logging
import select
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

CHANNEL = "dispatch_tasks_changed"
DEFAULT_RECONNECT_BACKOFF_S = 1.0
MAX_RECONNECT_BACKOFF_S = 30.0


class DispatchTasksListener:
    """Daemon thread that LISTENs on ``dispatch_tasks_changed`` and fans out."""

    _CONNECT_TIMEOUT_S = 10
    _LISTEN_TIMEOUT_S = 10

    def __init__(
        self,
        on_event: Callable[[dict[str, Any]], None],
        *,
        loop: Any | None = None,
        dsn: str | None = None,
        password: str | None = None,
    ) -> None:
        self._on_event = on_event
        self._loop = loop
        self._dsn = dsn
        self._password = password

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._conn: Any = None
        self._pg_available = False

    @staticmethod
    def _default_dsn() -> str:
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig.from_env()
        return (
            f"host={cfg.host} port={cfg.port} dbname={cfg.dbname}"
            f" user={cfg.user} connect_timeout=10"
        )

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        if not self._open_connection():
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="dispatch-tasks-listener", daemon=True
        )
        self._thread.start()
        return True

    def stop(self, *, timeout_s: float = 5.0) -> None:
        self._stop_event.set()
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
            self._conn = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_s)
        self._thread = None
        self._pg_available = False

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def pg_available(self) -> bool:
        return self._pg_available

    def _open_connection(self) -> bool:
        try:
            import psycopg2
            import psycopg2.extensions
        except ImportError:
            logger.warning("psycopg2 not installed; dispatch_tasks listener disabled")
            return False
        try:
            dsn = self._dsn or self._default_dsn()
            self._conn = psycopg2.connect(
                dsn,
                password=self._password,
                connect_timeout=self._CONNECT_TIMEOUT_S,
                options=f"-c statement_timeout={self._LISTEN_TIMEOUT_S * 1000}",
            )
            self._conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
            with self._conn.cursor() as cur:
                cur.execute(f"LISTEN {CHANNEL};")
            self._pg_available = True
            logger.info("DispatchTasksListener: LISTENing on '%s'", CHANNEL)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("DispatchTasksListener: failed to connect to PG: %s", exc)
            self._pg_available = False
            return False

    def _run(self) -> None:
        backoff = DEFAULT_RECONNECT_BACKOFF_S
        while not self._stop_event.is_set():
            if self._conn is None:
                if self._open_connection():
                    backoff = DEFAULT_RECONNECT_BACKOFF_S
                else:
                    self._stop_event.wait(timeout=backoff)
                    backoff = min(backoff * 2, MAX_RECONNECT_BACKOFF_S)
                    continue
            try:
                self._poll_once()
            except Exception:  # noqa: BLE001
                if not self._stop_event.is_set():
                    logger.warning(
                        "DispatchTasksListener: poll error, reconnecting", exc_info=True
                    )
                try:
                    if self._conn is not None:
                        self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
                self._pg_available = False

    def _poll_once(self) -> None:
        readable, _, _ = select.select([self._conn], [], [], 1.0)
        if not readable:
            return
        self._conn.poll()
        while self._conn.notifies:
            notify = self._conn.notifies.pop(0)
            self._dispatch(notify.payload)

    def _dispatch(self, payload_str: str) -> None:
        """Parse the JSON payload and forward to the callback.

        Schema (matches migration 019 ``dispatch_tasks_notify`` trigger):
          ``{op, dispatch_id, status, parent_session, worker_session}``
        """
        try:
            data = json.loads(payload_str)
        except json.JSONDecodeError:
            logger.warning(
                "DispatchTasksListener: malformed payload: %r", payload_str[:200]
            )
            return
        if not isinstance(data, dict) or "dispatch_id" not in data:
            logger.warning("DispatchTasksListener: unexpected payload shape: %r", data)
            return

        event = {
            "event": "dispatch_task_state_change",
            "dispatch_id": data.get("dispatch_id"),
            "status": data.get("status"),
            "parent_session": data.get("parent_session"),
            "worker_session": data.get("worker_session"),
            "op": data.get("op"),
            "source": "pg_notify",
        }
        try:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._safe_invoke, event)
            else:
                self._safe_invoke(event)
        except Exception:  # noqa: BLE001
            logger.warning("DispatchTasksListener: dispatch failed", exc_info=True)

    def _safe_invoke(self, event: dict[str, Any]) -> None:
        try:
            self._on_event(event)
        except Exception:  # noqa: BLE001
            logger.warning("DispatchTasksListener: callback raised", exc_info=True)


# Module-level singleton — dashboard creates one at startup, stops at shutdown.
_LISTENER: DispatchTasksListener | None = None


def get_listener() -> DispatchTasksListener | None:
    return _LISTENER


def set_listener(listener: DispatchTasksListener | None) -> None:
    global _LISTENER  # noqa: PLW0603
    _LISTENER = listener


def reset_listener() -> None:
    """Stop and drop the singleton (test-only)."""
    global _LISTENER  # noqa: PLW0603
    if _LISTENER is not None:
        _LISTENER.stop()
    _LISTENER = None

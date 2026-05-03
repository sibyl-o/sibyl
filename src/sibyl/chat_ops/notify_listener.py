"""Cross-process chat_actions fan-out via PG LISTEN/NOTIFY.

Companion to migration 010 ``trg_chat_actions_notify``. The dashboard
process spins up a :class:`ChatActionsListener` at startup, which opens
a dedicated PG connection, ``LISTEN``s on ``chat_actions_changed``, and
forwards each notification to an in-process callback (the portal's
``LiveEventBus.publish_sync``) so browser tabs see Telegram-driven and
CLI-driven approvals in real time.

The listener is structured as a background daemon thread (mirroring
``sibyl.learning.pg_event_bus._PgListener``) so a coroutine doesn't tie
up the FastAPI loop on a blocking ``select.select`` call. Notifications
are dispatched onto the loop via ``call_soon_threadsafe``.

Failure modes are handled defensively:
- PG unavailable at startup → logged warning, listener doesn't start;
  browser falls back to 30s polling. No exception propagates.
- Connection drops during operation → reconnect with exponential
  backoff, capped at 30s.
- Malformed payload → logged, skipped (best-effort delivery).

Cross-process callers (CLI ``sibyl chatops resolve``, ``halt_consumer``
subprocess, festina-gate-chat collector) need no code changes — the
trigger fires on every INSERT/UPDATE regardless of which connection
wrote the row.
"""

from __future__ import annotations

import json
import logging
import select
import threading
import time
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

CHANNEL = "chat_actions_changed"
DEFAULT_RECONNECT_BACKOFF_S = 1.0
MAX_RECONNECT_BACKOFF_S = 30.0


class ChatActionsListener:
    """Daemon thread that LISTENs on ``chat_actions_changed`` and fans out.

    Args:
        on_event: Callable invoked for each parsed notification with a
            ``dict`` payload. Typically ``bus.publish_sync`` from the
            portal's ``LiveEventBus``. Errors raised by the callback
            are swallowed — never break the listener loop.
        loop: Optional asyncio event loop. If provided, callbacks are
            scheduled via ``loop.call_soon_threadsafe`` so the callback
            runs on the FastAPI thread. If ``None``, the callback runs
            on the listener's daemon thread.
        dsn: Optional PG DSN. Defaults to env-derived via
            :class:`SibylDatabaseConfig`.
        password: PG password (kept off the DSN for log hygiene).
    """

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

    # ── Lifecycle ─────────────────────────────────────────────────

    def start(self) -> bool:
        """Open the PG connection + start the listener thread.

        Returns True if PG is reachable and the thread started, False
        otherwise (caller can rely on polling fallback).
        """
        if self._thread is not None and self._thread.is_alive():
            return True
        if not self._open_connection():
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name="chat-actions-listener", daemon=True)
        self._thread.start()
        return True

    def stop(self, *, timeout_s: float = 5.0) -> None:
        """Stop the listener thread and close the connection."""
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

    # ── Internal ──────────────────────────────────────────────────

    # PG connect + LISTEN can hang indefinitely if the network drops a
    # half-open TCP socket, so we cap both with explicit wall-clock
    # timeouts. Audit 2026-05-02 M10 / W3 MEDIUM. The dashboard's
    # startup hook waits on ``_open_connection`` synchronously — without
    # this cap a stuck PG instance freezes the entire app boot.
    _CONNECT_TIMEOUT_S = 10
    _LISTEN_TIMEOUT_S = 10

    def _open_connection(self) -> bool:
        try:
            import psycopg2
            import psycopg2.extensions
        except ImportError:
            logger.warning("psycopg2 not installed; chat_actions listener disabled")
            return False
        try:
            dsn = self._dsn or self._default_dsn()
            # ``connect_timeout`` is honoured by libpq at the TCP level —
            # bounded handshake even if the server's TCP stack went away
            # without a RST. Setting a per-statement ``statement_timeout``
            # in the ``options`` arg gives us a similar cap on the LISTEN
            # query itself, so both halves of the connect+subscribe
            # sequence are bounded.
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
            logger.info("ChatActionsListener: LISTENing on '%s'", CHANNEL)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("ChatActionsListener: failed to connect to PG: %s", exc)
            self._pg_available = False
            return False

    def _run(self) -> None:
        """Main poll loop. Reconnects with backoff on connection loss."""
        backoff = DEFAULT_RECONNECT_BACKOFF_S
        while not self._stop_event.is_set():
            if self._conn is None:
                # Reconnect path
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
                    logger.warning("ChatActionsListener: poll error, reconnecting", exc_info=True)
                # Drop the connection; the loop top will reconnect.
                try:
                    if self._conn is not None:
                        self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
                self._pg_available = False

    def _poll_once(self) -> None:
        """One iteration of select-and-dispatch on the LISTEN connection."""
        readable, _, _ = select.select([self._conn], [], [], 1.0)
        if not readable:
            return
        self._conn.poll()
        while self._conn.notifies:
            notify = self._conn.notifies.pop(0)
            self._dispatch(notify.payload)

    def _dispatch(self, payload_str: str) -> None:
        """Parse the JSON payload and forward to the callback.

        Schema (matches migration 010 ``chat_actions_notify`` trigger):
          ``{op, action_id, kind, status, session_id}``
        We wrap it in our standard ``chat_action_state_change`` event
        envelope so subscribers can use the same handler as the
        in-process publish path.
        """
        try:
            data = json.loads(payload_str)
        except json.JSONDecodeError:
            logger.warning("ChatActionsListener: malformed payload: %r", payload_str[:200])
            return
        if not isinstance(data, dict) or "action_id" not in data:
            logger.warning("ChatActionsListener: unexpected payload shape: %r", data)
            return

        event = {
            "event": "chat_action_state_change",
            "action_id": data.get("action_id"),
            "kind": data.get("kind"),
            "status": data.get("status"),
            "session_id": data.get("session_id"),
            "op": data.get("op"),
            "source": "pg_notify",
        }
        try:
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self._safe_invoke, event)
            else:
                self._safe_invoke(event)
        except Exception:  # noqa: BLE001
            # Loop may have been closed — log and continue.
            logger.warning("ChatActionsListener: dispatch failed", exc_info=True)

    def _safe_invoke(self, event: dict[str, Any]) -> None:
        try:
            self._on_event(event)
        except Exception:  # noqa: BLE001
            logger.warning("ChatActionsListener: callback raised", exc_info=True)


# Module-level singleton — the dashboard creates one at startup and
# stops it at shutdown. Tests can call reset_listener() for isolation.
_LISTENER: ChatActionsListener | None = None


def get_listener() -> ChatActionsListener | None:
    return _LISTENER


def set_listener(listener: ChatActionsListener | None) -> None:
    global _LISTENER  # noqa: PLW0603
    _LISTENER = listener


def reset_listener() -> None:
    """Stop and drop the singleton (test-only)."""
    global _LISTENER  # noqa: PLW0603
    if _LISTENER is not None:
        _LISTENER.stop()
    _LISTENER = None


# Suppress timing flakes: a small sleep helps callers that immediately
# stop after start during tests. Exposed for monkey-patching.
def _sleep(seconds: float) -> None:
    time.sleep(seconds)

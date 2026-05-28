"""LISTEN sibyl_kill_switch → APNs push daemon.

Subscribes to the same ``NOTIFY sibyl_kill_switch`` channel the kill-switch
investigator uses, and on every *trip* fans an alert push out to all active
iOS device tokens. Always-on systemd unit:
``deploy/systemd-user/sibyl-apns-notifier.service``.

Run:  python -m sibyl.push.apns_notifier
Test: python -m sibyl.push.apns_notifier --test   # push a test alert, then exit
"""

from __future__ import annotations

import json
import logging
import select
import sys
import threading
import time
from typing import Any

from sibyl.push.apns_client import ApnsClient, ApnsConfigError
from sibyl.push.device_store import DeviceStore

logger = logging.getLogger(__name__)

CHANNEL = "sibyl_kill_switch"
_CONNECT_TIMEOUT_S = 10
_RECONNECT_BACKOFF_S = 5.0
_MAX_BACKOFF_S = 120.0


class ApnsNotifier:
    def __init__(
        self,
        client: ApnsClient | None = None,
        store: DeviceStore | None = None,
    ) -> None:
        self._client = client or ApnsClient()
        self._store = store or DeviceStore()
        self._conn: Any = None
        self._stop = threading.Event()

    # ── connection ────────────────────────────────────────────────────────
    def _open(self) -> bool:
        try:
            import psycopg2
            import psycopg2.extensions

            from sibyl.db import SibylDatabaseConfig
        except ImportError:
            logger.warning("psycopg2 not installed; apns_notifier disabled")
            return False
        try:
            cfg = SibylDatabaseConfig.from_env()
            dsn = (
                f"host={cfg.host} port={cfg.port} dbname={cfg.dbname}"
                f" user={cfg.user} connect_timeout={_CONNECT_TIMEOUT_S}"
            )
            self._conn = psycopg2.connect(dsn, password=cfg.password or "")
            self._conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
            with self._conn.cursor() as cur:
                cur.execute(f"LISTEN {CHANNEL};")
            logger.info("apns_notifier: LISTENing on '%s'", CHANNEL)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("apns_notifier: PG connect failed: %s", exc)
            self._conn = None
            return False

    # ── loop ──────────────────────────────────────────────────────────────
    def run(self) -> None:
        backoff = _RECONNECT_BACKOFF_S
        while not self._stop.is_set():
            if self._conn is None:
                if self._open():
                    backoff = _RECONNECT_BACKOFF_S
                else:
                    self._stop.wait(backoff)
                    backoff = min(backoff * 2, _MAX_BACKOFF_S)
                    continue
            try:
                self._poll_once()
            except Exception as exc:  # noqa: BLE001
                logger.warning("apns_notifier: poll error, reconnecting: %s", exc)
                self._close()
                self._stop.wait(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF_S)

    def _poll_once(self) -> None:
        readable, _, _ = select.select([self._conn], [], [], 1.0)
        if not readable:
            return
        self._conn.poll()
        while self._conn.notifies:
            note = self._conn.notifies.pop(0)
            self._handle(note.payload)

    def _close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass
        self._conn = None

    def stop(self) -> None:
        self._stop.set()
        self._close()

    # ── trip → push ─────────────────────────────────────────────────────────
    def _handle(self, payload_json: str) -> None:
        try:
            meta = json.loads(payload_json)
        except (json.JSONDecodeError, TypeError):
            logger.warning("apns_notifier: malformed NOTIFY payload: %r", payload_json[:200])
            return
        if meta.get("event_type") != "trip":
            return
        strategy, reason = self._event_detail(meta.get("id"), meta.get("domain"))
        title = "🛑 Kill switch tripped"
        body = f"{strategy}: {reason}" if reason else strategy
        self.push(title, body, extra={"kind": "kill_switch", "strategy": strategy})

    def _event_detail(self, event_id: Any, domain: Any) -> tuple[str, str]:
        """Best-effort strategy/reason from the sibyl_events row."""
        strategy = str(domain) if domain else "strategy"
        reason = ""
        if not isinstance(event_id, int):
            return strategy, reason
        try:
            from sibyl.db import SibylDatabase

            row = SibylDatabase().fetch_one_dict(
                "SELECT payload, domain FROM sibyl_events WHERE id = %s", (event_id,)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("apns_notifier: event lookup failed: %s", exc)
            return strategy, reason
        if not row:
            return strategy, reason
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        if isinstance(payload, dict):
            strategy = str(payload.get("strategy") or row.get("domain") or strategy)
            reason = str(payload.get("reason") or payload.get("halt_type") or "")
        return strategy, reason

    def push(self, title: str, body: str, *, extra: dict | None = None) -> int:
        """Send an alert to all active tokens; prune dead ones. Returns #sent OK."""
        tokens = self._store.active_tokens()
        if not tokens:
            logger.info("apns_notifier: no active device tokens; skipping push")
            return 0
        try:
            results = self._client.send_to_all(tokens, title, body, extra=extra)
        except ApnsConfigError as exc:
            logger.error("apns_notifier: APNs not configured: %s", exc)
            return 0
        ok = 0
        for r in results:
            if r.ok:
                ok += 1
            elif r.unregistered:
                logger.info("apns_notifier: deactivating dead token (%s)", r.reason)
                self._store.deactivate(r.token)
            else:
                logger.warning("apns_notifier: push failed %s: %s", r.status, r.reason)
        logger.info("apns_notifier: pushed '%s' to %d/%d tokens", title, ok, len(tokens))
        return ok


def main() -> int:
    if "--test" in sys.argv:
        n = ApnsNotifier().push(
            "✅ Sibyl push is live",
            f"Test alert at {time.strftime('%H:%M:%S')}. Kill-switch + P&L alerts arrive here.",
            extra={"kind": "test"},
        )
        print(f"sent test push to {n} device(s)")
        return 0
    ApnsNotifier().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

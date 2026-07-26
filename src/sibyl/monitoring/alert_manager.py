"""
Alert dispatch with cooldown for prediction market trading.

Always logs alerts locally; optionally POSTs to a webhook URL (Slack,
Discord, PagerDuty, etc.). Per-title cooldown prevents alert fatigue
during high-frequency events.

Usage:
    from sibyl.monitoring.alert_manager import AlertManager, AlertConfig

    mgr = AlertManager(AlertConfig(webhook_url="https://hooks.slack.com/..."))
    mgr.alert(AlertLevel.WARNING, "Drawdown Warning", "5% drawdown reached")
"""

from __future__ import annotations

import json
import logging
import os
import platform
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_LEVEL_RANK = {
    "info": 0,
    "warning": 1,
    "error": 2,
    "critical": 3,
}

_LEVEL_EMOJI = {
    "info": "ℹ️",
    "warning": "⚠️",
    "error": "❗",
    "critical": "🚨",
}


class AlertLevel(StrEnum):
    """Alert severity levels."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass
class AlertConfig:
    """Configuration for alert dispatch."""

    webhook_url: str | None = None
    alert_cooldown_seconds: int = 300
    enabled: bool = True
    log_dir: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_min_level: AlertLevel = AlertLevel.CRITICAL


@dataclass
class Alert:
    """A dispatched alert."""

    level: AlertLevel
    title: str
    message: str
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))
    metadata: dict | None = None


def _default_log_dir() -> Path:
    """Resolve the alerts log dir robustly against the operator's cwd.

    Precedence: ``SIBYL_DATA_DIR``/logs → walk up to the repo root
    (``pyproject.toml``) + ``data/logs`` → ``Path.cwd()/data/logs``.
    The bare ``Path.cwd()`` fallback used previously silently scattered
    ``critical_alerts.jsonl`` / ``failed_alerts.jsonl`` into the repo root
    whenever an AlertManager ran without a configured ``log_dir`` (e.g. a
    script started from the checkout) — found 2026-06-04 in a doc-sync
    audit. Mirrors ``recommendations._default_queue_dir``.
    """
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "logs"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "logs"
        cur = cur.parent
    return Path.cwd() / "data" / "logs"


class AlertManager:
    """Dispatches alerts with per-title cooldown.

    Always logs alerts via Python logging. If a webhook_url is configured,
    also POSTs the alert payload with retry. Webhook failures are logged
    and counted to avoid silent alert loss.
    """

    def __init__(self, config: AlertConfig | None = None, *, incident_hook: Any = None):
        self.config = config or AlertConfig()
        self._last_alert_time: dict[str, datetime] = {}
        self._total_alerts = 0
        self._suppressed_alerts = 0
        self._failed_alerts = 0
        self._warning_counter = 0
        # Limit concurrent webhook sends to prevent thread explosion
        # under burst alert conditions.  Allow up to 3 concurrent sends
        # so a single slow webhook doesn't block all other alerts.
        self._webhook_semaphore = threading.BoundedSemaphore(3)
        # Telegram has a separate semaphore so a slow webhook doesn't
        # starve the path that pages a human.
        self._telegram_semaphore = threading.BoundedSemaphore(2)
        # Incident bridge: callable (level, title, message, metadata) fired
        # fail-soft after routing. `level` is AlertLevel.value (str).
        self._incident_hook = incident_hook

    def alert(
        self,
        level: AlertLevel,
        title: str,
        message: str,
        metadata: dict | None = None,
    ) -> Alert | None:
        """Dispatch an alert with escalation tiers.

        Escalation routing:
        - INFO: log only (structlog info)
        - WARNING: log + increment warning counter
        - ERROR: log + webhook (if configured)
        - CRITICAL: log + webhook + write to critical_alerts.jsonl + bypass cooldown

        Returns the Alert if dispatched, None if suppressed or disabled.
        """
        if not self.config.enabled:
            return None

        if not self._check_cooldown(title, level):
            self._suppressed_alerts += 1
            return None

        alert = Alert(
            level=level,
            title=title,
            message=message,
            metadata=metadata,
        )

        self._last_alert_time[title] = alert.timestamp
        self._total_alerts += 1

        # Always log at the appropriate level
        log_level = {
            AlertLevel.INFO: logging.INFO,
            AlertLevel.WARNING: logging.WARNING,
            AlertLevel.ERROR: logging.ERROR,
            AlertLevel.CRITICAL: logging.CRITICAL,
        }.get(level, logging.INFO)
        logger.log(log_level, "[%s] %s: %s", level.value.upper(), title, message)

        # Tiered escalation routing
        if level == AlertLevel.WARNING:
            # WARNING: log + increment counter (no webhook — saves semaphore capacity)
            self._warning_counter += 1

        elif level == AlertLevel.ERROR:
            # ERROR: log + webhook
            if self.config.webhook_url:
                self._send_webhook(alert)

        elif level == AlertLevel.CRITICAL:
            # CRITICAL: log + webhook + write to critical_alerts.jsonl
            if self.config.webhook_url:
                self._send_webhook(alert)
            self._write_critical_alert(alert)

        # INFO: log only (already done above) — no webhook, no file write

        # Telegram fan-out (independent of webhook, gated by min_level)
        if self._meets_telegram_threshold(level):
            self._send_telegram(alert)

        # Incident bridge (spec §5): fan into the incident source-of-truth.
        # Fail-soft — a broken hook must never break alert dispatch.
        if self._incident_hook is not None:
            try:
                self._incident_hook(level.value, title, message, metadata or {})
            except Exception:  # noqa: BLE001
                logger.warning("incident_hook raised", exc_info=True)

        return alert

    # ------------------------------------------------------------------
    # Convenience methods
    # ------------------------------------------------------------------

    def alert_fill(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
        pnl_cents: int = 0,
    ) -> Alert | None:
        """Alert on a fill."""
        msg = f"{side} {quantity}x {contract_id} @{price_cents}¢"
        if pnl_cents:
            msg += f" (P&L: {pnl_cents}¢)"
        return self.alert(
            AlertLevel.INFO,
            "Fill",
            msg,
            {
                "contract_id": contract_id,
                "side": side,
                "price_cents": price_cents,
                "quantity": quantity,
                "pnl_cents": pnl_cents,
            },
        )

    def alert_risk_breach(
        self,
        layer: str,
        reason: str,
        contract_id: str,
    ) -> Alert | None:
        """Alert on a risk layer blocking a trade."""
        return self.alert(
            AlertLevel.WARNING,
            f"Risk Breach: {layer}",
            f"{reason} (contract: {contract_id})",
            {"event_type": "risk_breach", "layer": layer, "contract_id": contract_id},
        )

    def alert_kill_switch(self, reason: str, equity_cents: int) -> Alert | None:
        """Alert on kill switch activation."""
        return self.alert(
            AlertLevel.CRITICAL,
            "Kill Switch Activated",
            f"{reason} (equity: ${equity_cents / 100:.2f})",
            {"event_type": "kill_switch", "reason": reason, "equity_cents": equity_cents},
        )

    def alert_drawdown_warning(
        self,
        drawdown_pct: float,
        equity_cents: int,
    ) -> Alert | None:
        """Alert on drawdown reaching a warning threshold."""
        return self.alert(
            AlertLevel.WARNING,
            "Drawdown Warning",
            f"Drawdown at {drawdown_pct:.1%} (equity: ${equity_cents / 100:.2f})",
            {"event_type": "drawdown", "drawdown_pct": drawdown_pct, "equity_cents": equity_cents},
        )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _check_cooldown(self, title: str, level: AlertLevel = AlertLevel.INFO) -> bool:
        """Check if enough time has passed since the last alert with this title.

        CRITICAL alerts always bypass cooldown so kill-switch activations
        and other high-severity events are never silently suppressed.
        """
        if level == AlertLevel.CRITICAL:
            return True
        last = self._last_alert_time.get(title)
        if last is None:
            return True
        elapsed = (datetime.now(UTC) - last).total_seconds()
        return elapsed >= self.config.alert_cooldown_seconds

    def _meets_telegram_threshold(self, level: AlertLevel) -> bool:
        """True if `level` is at or above `config.telegram_min_level`."""
        return _LEVEL_RANK[level.value] >= _LEVEL_RANK[self.config.telegram_min_level.value]

    def _send_telegram(self, alert: Alert) -> None:
        """Best-effort POST to api.telegram.org. No retries, never raises.

        Resolves token/chat_id from config first, then env vars
        TELEGRAM_BOT_TOKEN / TELEGRAM_USER_ID (matching the convention
        in chat_ops/telegram_sender.py and deploy/claude-routines/).
        Missing token or chat_id → log debug and return.
        """
        token = self.config.telegram_bot_token or os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = self.config.telegram_chat_id or os.environ.get("TELEGRAM_USER_ID")
        if not token or not chat_id:
            logger.debug("Telegram skipped for '%s' — missing token or chat_id", alert.title)
            return

        try:
            import httpx
        except ImportError:
            logger.warning("httpx not installed, cannot send telegram for: %s", alert.title)
            self._failed_alerts += 1
            return

        emoji = _LEVEL_EMOJI.get(alert.level.value, "")
        text = (
            f"{emoji} [{alert.level.value.upper()}] {alert.title}\n"
            f"{alert.message}\n"
            f"host={platform.node()}"
        )
        payload = {"chat_id": chat_id, "text": text}
        url = f"https://api.telegram.org/bot{token}/sendMessage"

        acquired = self._telegram_semaphore.acquire(timeout=5.0)
        if not acquired:
            logger.warning("Telegram semaphore acquire timed out for '%s'", alert.title)
            self._failed_alerts += 1
            return
        try:
            with httpx.Client(timeout=5.0) as client:
                client.post(url, json=payload)
        except Exception as exc:
            self._failed_alerts += 1
            logger.warning("Telegram delivery failed for '%s': %s", alert.title, exc)
        finally:
            self._telegram_semaphore.release()

    def _send_webhook(self, alert: Alert) -> None:
        """POST alert to webhook URL with retry (3 attempts, exponential backoff).

        Uses a bounded semaphore (capacity 3, 5s acquire timeout) to
        prevent unbounded concurrent webhook sends when alerts fire in
        rapid succession.  If all retries fail the alert payload is
        appended to ``failed_alerts.jsonl`` in the configured log
        directory so alerts are never truly lost.
        """

        backoffs = [0.5, 2.0, 5.0]

        try:
            import httpx
        except ImportError:
            logger.warning("httpx not installed, cannot send webhook for: %s", alert.title)
            self._failed_alerts += 1
            return

        payload: dict[str, Any] = {
            "level": alert.level.value,
            "title": alert.title,
            "message": alert.message,
            "timestamp": alert.timestamp.isoformat(),
            "hostname": platform.node(),
            "correlation_id": uuid.uuid4().hex[:12],
        }
        if alert.metadata:
            payload["metadata"] = alert.metadata

        acquired = self._webhook_semaphore.acquire(timeout=5.0)
        if not acquired:
            logger.warning(
                "Webhook semaphore acquire timed out for '%s'; writing to fallback",
                alert.title,
            )
            self._failed_alerts += 1
            self._write_failed_alert(payload)
            return
        try:
            last_exc: Exception | None = None
            for attempt, backoff in enumerate(backoffs, 1):
                try:
                    with httpx.Client(timeout=5.0) as client:
                        client.post(self.config.webhook_url, json=payload)  # type: ignore[arg-type]
                    return  # Success
                except Exception as exc:
                    last_exc = exc
                    logger.debug(
                        "Webhook attempt %d/%d failed for '%s': %s",
                        attempt,
                        len(backoffs),
                        alert.title,
                        exc,
                    )
                    if attempt < len(backoffs):
                        time.sleep(backoff)

            # All retries exhausted — persist to JSONL so alert is not lost
            self._failed_alerts += 1
            logger.critical(
                "Webhook delivery FAILED after %d attempts for '%s': %s",
                len(backoffs),
                alert.title,
                last_exc,
            )
            self._write_failed_alert(payload)
        finally:
            self._webhook_semaphore.release()

    def _write_critical_alert(self, alert: Alert) -> None:
        """Append a CRITICAL alert to ``critical_alerts.jsonl``.

        Ensures critical events are always persisted to disk regardless
        of webhook success.  Falls back to ``SIBYL_DATA_DIR/logs`` (or the
        repo's ``data/logs``) if no ``log_dir`` is configured.
        """
        try:
            log_dir = Path(self.config.log_dir) if self.config.log_dir else _default_log_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            path = log_dir / "critical_alerts.jsonl"
            payload: dict[str, Any] = {
                "level": alert.level.value,
                "title": alert.title,
                "message": alert.message,
                "timestamp": alert.timestamp.isoformat(),
                "hostname": platform.node(),
            }
            if alert.metadata:
                payload["metadata"] = alert.metadata
            with path.open("a") as fh:
                fh.write(json.dumps(payload, default=str) + "\n")
            logger.debug("Critical alert written to %s", path)
        except Exception as exc:
            logger.error("Could not write critical alert to JSONL: %s", exc)

    def _write_failed_alert(self, payload: dict[str, Any]) -> None:
        """Append a failed alert payload to ``failed_alerts.jsonl``.

        Falls back to ``SIBYL_DATA_DIR/logs`` (or the repo's ``data/logs``)
        if no ``log_dir`` is configured.  File-write errors are logged but
        never propagated.
        """
        try:
            log_dir = Path(self.config.log_dir) if self.config.log_dir else _default_log_dir()
            log_dir.mkdir(parents=True, exist_ok=True)
            path = log_dir / "failed_alerts.jsonl"
            with path.open("a") as fh:
                fh.write(json.dumps(payload, default=str) + "\n")
            logger.info("Failed alert written to %s", path)
        except Exception as exc:
            logger.error("Could not write failed alert to JSONL: %s", exc)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def summary(self) -> dict:
        """Get alert manager summary."""
        token = self.config.telegram_bot_token or os.environ.get("TELEGRAM_BOT_TOKEN")
        chat_id = self.config.telegram_chat_id or os.environ.get("TELEGRAM_USER_ID")
        return {
            "enabled": self.config.enabled,
            "webhook_configured": self.config.webhook_url is not None,
            "telegram_configured": bool(token and chat_id),
            "telegram_min_level": self.config.telegram_min_level.value,
            "total_alerts": self._total_alerts,
            "suppressed_alerts": self._suppressed_alerts,
            "failed_alerts": self._failed_alerts,
            "warning_counter": self._warning_counter,
            "cooldown_seconds": self.config.alert_cooldown_seconds,
        }

"""Trading system heartbeat monitor.

Writes a heartbeat file every N seconds. An external watchdog (systemd,
cron, or the ops dashboard) checks the file's mtime to detect if the
trading loop is frozen or dead.

Also monitors kill switch state and writes alerts to a JSONL file
that can be consumed by any notification system (email, Slack, SMS).

Usage:
    heartbeat = HeartbeatMonitor(
        heartbeat_path="/tmp/sibyl-heartbeat",
        alert_path="data/alerts.jsonl",
    )
    heartbeat.pulse()           # Call every poll cycle
    heartbeat.check_kill_switch(risk_manager)  # Check after each cycle
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Default paths
DEFAULT_HEARTBEAT_PATH = "/tmp/sibyl-heartbeat"
DEFAULT_ALERT_PATH = "data/alerts.jsonl"


class HeartbeatMonitor:
    """Lightweight heartbeat + alert monitor for the trading system.

    The heartbeat file is a simple text file whose mtime indicates
    the last time the trading loop was alive. External monitors can
    check: ``time.time() - os.path.getmtime(heartbeat_path) > threshold``.

    Alerts are written to a JSONL file for async consumption.
    """

    def __init__(
        self,
        heartbeat_path: str = DEFAULT_HEARTBEAT_PATH,
        alert_path: str = DEFAULT_ALERT_PATH,
        *,
        min_pulse_interval_s: float = 10.0,
    ) -> None:
        self._heartbeat_path = Path(heartbeat_path)
        self._alert_path = Path(alert_path)
        self._min_interval = min_pulse_interval_s
        self._last_pulse: float = 0.0
        self._kill_switch_alerted = False

    def pulse(self) -> None:
        """Write heartbeat file (rate-limited to min_pulse_interval_s)."""
        now = time.monotonic()
        if now - self._last_pulse < self._min_interval:
            return

        try:
            self._heartbeat_path.write_text(f"{datetime.now(UTC).isoformat()}\n")
            self._last_pulse = now
        except OSError:
            logger.debug("Heartbeat write failed", exc_info=True)

    def check_kill_switch(self, risk_manager: object) -> None:
        """Check kill switch state and alert if triggered.

        Only alerts once per trigger (resets when kill switch is re-armed).
        """
        ks = getattr(risk_manager, "kill_switch", None)
        if ks is None:
            return

        is_triggered = getattr(ks, "is_triggered", False)

        if is_triggered and not self._kill_switch_alerted:
            event = getattr(ks, "trigger_event", None)
            reason = event.reason if event else "unknown"
            self._write_alert(
                level="CRITICAL",
                alert_type="kill_switch_triggered",
                message=f"Kill switch triggered: {reason}",
                details={
                    "reason": reason,
                    "trigger_value": getattr(event, "trigger_value", 0),
                    "threshold": getattr(event, "threshold", 0),
                    "equity_cents": getattr(event, "equity_at_trigger_cents", 0),
                },
            )
            self._kill_switch_alerted = True
            logger.critical("ALERT: Kill switch triggered: %s", reason)

        elif not is_triggered and self._kill_switch_alerted:
            self._kill_switch_alerted = False
            self._write_alert(
                level="INFO",
                alert_type="kill_switch_re_armed",
                message="Kill switch re-armed",
            )

    def alert(
        self,
        level: str,
        alert_type: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        """Write a custom alert."""
        self._write_alert(level, alert_type, message, details)

    def _write_alert(
        self,
        level: str,
        alert_type: str,
        message: str,
        details: dict | None = None,
    ) -> None:
        """Append alert to JSONL file."""
        entry: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": level,
            "type": alert_type,
            "message": message,
        }
        if details:
            entry["details"] = details

        try:
            self._alert_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._alert_path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            logger.debug("Alert write failed", exc_info=True)

    @property
    def heartbeat_path(self) -> Path:
        return self._heartbeat_path

    @property
    def alert_path(self) -> Path:
        return self._alert_path

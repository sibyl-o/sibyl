#!/usr/bin/env python3
"""Paper-daemon watchdog — alert when an expected paper trader is not running.

Born from the 2026-07-07 incident: ``sibyl-paper-mlb`` was stopped (unit
DISABLED, not crashed) mid-season and nothing noticed for 4 days — the only
sports domain with live settled measurement went dark and the gap is
unrecoverable. systemd can't alert on "disabled + inactive" by itself, and
the dashboard's freshness panel only covers data sources.

Checks every unit in ``SIBYL_PAPER_WATCHDOG_UNITS`` (comma-separated,
defaults below) via ``systemctl --user is-active``, writes a status JSON for
the ops dashboard, and fires a webhook (``SIBYL_WEBHOOK_URLS`` routing) when
any expected unit is not active. Deliberately checks a HARDCODED expected
list rather than enabled-units — a wrongly *disabled* unit is exactly the
failure mode that must alert.

Fail-soft: always exits 0 (a broken watchdog must never look like a broken
daemon); webhook failures are logged and swallowed.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("paper_daemon_watchdog")

# Year-round paper daemons: pollers idle harmlessly off-season, so "active"
# is the correct expectation in every month. Cohort/shadow runners are
# deliberately NOT default-listed (they come and go by campaign) — extend
# via the env var when one becomes load-bearing.
DEFAULT_UNITS = (
    "sibyl-paper-mlb",
    "sibyl-paper-nhl",
    "sibyl-paper-nfl",
    "sibyl-paper-crypto",
    "sibyl-paper-economics",
    "sibyl-paper-equities",
    "sibyl-paper-weather",
)

STATUS_PATH = Path(os.environ.get("SIBYL_PAPER_WATCHDOG_STATUS", "/tmp/sibyl-paper-health.json"))


def _expected_units() -> list[str]:
    raw = os.environ.get("SIBYL_PAPER_WATCHDOG_UNITS", "")
    if raw.strip():
        units = [u.strip() for u in raw.split(",") if u.strip()]
        if units:
            return units
        # A malformed env var (",", whitespace) must not silently disable
        # ALL monitoring — fall back loudly to the defaults.
        logger.error("SIBYL_PAPER_WATCHDOG_UNITS resolved to an empty list — using defaults")
    return list(DEFAULT_UNITS)


def _unit_state(unit: str) -> str:
    """Return systemd active-state for a user unit ('active', 'inactive', ...)."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return (proc.stdout or "unknown").strip() or "unknown"
    except Exception:  # noqa: BLE001 — SAFETY: watchdog must never crash on a probe
        return "check-failed"


def _notify(unhealthy: dict[str, str]) -> bool:
    """Fire the webhook; return True only when a real alert was dispatched."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        if not getattr(notifier.config, "enabled", False):
            # A watchdog that "alerts" into a disabled notifier is the exact
            # 2026-07-07 silence it exists to prevent — say so loudly.
            logger.error(
                "SIBYL_WEBHOOK_URLS not configured — paper daemons unhealthy "
                "but NO alert can be delivered: %s",
                unhealthy,
            )
            return False
        names = ", ".join(f"{u}={s}" for u, s in sorted(unhealthy.items()))
        return bool(
            notifier.notify_sync(
                "paper_daemon_down",
                f"Paper daemon(s) not active: {names}",
                details={"units": unhealthy},
                severity="critical",
            )
        )
    except Exception:  # noqa: BLE001 — SAFETY: alerting is best-effort, never fatal
        logger.warning("watchdog webhook failed", exc_info=True)
        return False


REALERT_SECONDS = int(os.environ.get("SIBYL_PAPER_WATCHDOG_REALERT_S", "3600"))


def _previous_status() -> dict:
    try:
        loaded = json.loads(STATUS_PATH.read_text())
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001 — SAFETY: missing/corrupt state = fresh start
        return {}


def _notify_recovery(recovered: list[str]) -> None:
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        if getattr(notifier.config, "enabled", False):
            notifier.notify_sync(
                "paper_daemon_recovered",
                f"Paper daemon(s) active again: {', '.join(recovered)}",
                details={"units": recovered},
                severity="info",
            )
    except Exception:  # noqa: BLE001 — SAFETY: best-effort
        logger.debug("recovery webhook failed", exc_info=True)


def main() -> int:
    units = _expected_units()
    states = {u: _unit_state(u) for u in units}
    unhealthy = {u: s for u, s in states.items() if s != "active"}

    # Flap control: alert on TRANSITION (unhealthy set changed) or hourly
    # re-alert while still down — not every 10-minute tick. Recovery gets one
    # notification. State lives in the status JSON (/tmp = tmpfs on gmk, so a
    # reboot re-alerts once — acceptable).
    prev = _previous_status()
    prev_unhealthy = {u for u, st in (prev.get("states") or {}).items() if st != "active"}
    last_alert_at = prev.get("last_alert_at")
    now = datetime.now(UTC)
    alerted_at = last_alert_at

    if unhealthy:
        logger.warning("unhealthy paper daemons: %s", unhealthy)
        changed = set(unhealthy) != prev_unhealthy
        stale = True
        if last_alert_at:
            try:
                elapsed = (now - datetime.fromisoformat(last_alert_at)).total_seconds()
                stale = elapsed >= REALERT_SECONDS
            except ValueError:
                stale = True
        if (changed or stale) and _notify(unhealthy):
            alerted_at = now.isoformat()
    else:
        if prev_unhealthy:
            _notify_recovery(sorted(prev_unhealthy))
        logger.info("all %d paper daemons active", len(units))
        alerted_at = None

    status = {
        "checked_at": now.isoformat(),
        "expected": units,
        "states": states,
        "healthy": not unhealthy,
        "last_alert_at": alerted_at,
    }
    try:
        STATUS_PATH.write_text(json.dumps(status, indent=1))
    except Exception:  # noqa: BLE001 — SAFETY: status file is advisory only
        logger.warning("could not write %s", STATUS_PATH, exc_info=True)

    return 0  # fail-soft always


if __name__ == "__main__":
    sys.exit(main())

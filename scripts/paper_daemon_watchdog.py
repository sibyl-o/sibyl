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
        return [u.strip() for u in raw.split(",") if u.strip()]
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


def _notify(unhealthy: dict[str, str]) -> None:
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier

        notifier = WebhookNotifier.from_env()
        names = ", ".join(f"{u}={s}" for u, s in sorted(unhealthy.items()))
        notifier.notify_sync(
            "paper_daemon_down",
            f"Paper daemon(s) not active: {names}",
            details={"units": unhealthy},
            severity="critical",
        )
    except Exception:  # noqa: BLE001 — SAFETY: alerting is best-effort, never fatal
        logger.warning("watchdog webhook failed", exc_info=True)


def main() -> int:
    units = _expected_units()
    states = {u: _unit_state(u) for u in units}
    unhealthy = {u: s for u, s in states.items() if s != "active"}

    status = {
        "checked_at": datetime.now(UTC).isoformat(),
        "expected": units,
        "states": states,
        "healthy": not unhealthy,
    }
    try:
        STATUS_PATH.write_text(json.dumps(status, indent=1))
    except Exception:  # noqa: BLE001 — SAFETY: status file is advisory only
        logger.warning("could not write %s", STATUS_PATH, exc_info=True)

    if unhealthy:
        logger.warning("unhealthy paper daemons: %s", unhealthy)
        _notify(unhealthy)
    else:
        logger.info("all %d paper daemons active", len(units))
    return 0  # fail-soft always


if __name__ == "__main__":
    sys.exit(main())

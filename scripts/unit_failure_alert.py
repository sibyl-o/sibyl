#!/usr/bin/env python3
"""Instant unit-failure alert — the ``OnFailure=sibyl-alert@%n.service`` target.

The 2026-07 liveness audit found ZERO ``OnFailure=`` directives across the
~460-unit fleet — systemd itself could never page anyone. The 15-min
``scripts/unit_liveness_sweeper.py`` (PR #1372) covers the BROAD gap; this
script is the systemd-native INSTANT path for the curated critical set that
carries ``OnFailure=sibyl-alert@%n.service`` (both scopes have a template:
``deploy/systemd/sibyl-alert@.service`` and
``deploy/systemd-user/sibyl-alert@.service`` — OnFailure can only reference
units in the SAME scope).

Usage::

    unit_failure_alert.py [--user] <unit-name>

Scope: with ``--user`` (passed by the user-scope template) only the user
manager is queried. Without it, the system manager is tried first and the
user manager is the fallback when the unit is unknown at system scope.

Gathers ``systemctl [--user] status <unit> -n 15 --no-pager`` (a 15-line
journal tail rides along in status output) and fires the webhook notifier
with event type "system" at critical severity. When the notifier is
unconfigured it logs a LOUD error (an alerter that cannot deliver is the
exact silence this unit exists to prevent) — same pattern as
``scripts/unit_liveness_sweeper.py::_default_notify``.

Fail-soft: NEVER raises and ALWAYS exits 0 — an alert helper that fails
hard would itself land in ``systemctl --failed`` and crash-loop into noise.
Malformed/empty status output still alerts with whatever was gathered.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("unit_failure_alert")

# systemctl status exit codes (systemctl(1)): 0=active, 3=inactive/failed
# (still prints status + journal tail — the NORMAL case here), 4=no such
# unit. Only 4 means "wrong scope, try the other manager".
_RC_NO_SUCH_UNIT = 4

# Journal lines requested from `systemctl status -n`.
JOURNAL_LINES = 15

# Hard cap on the status text shipped in webhook details — webhook bodies
# are not a log-shipping channel.
MAX_DETAIL_CHARS = 4000


# ---------------------------------------------------------------------------
# Command runner (injectable so tests feed fixture output without systemd)
# ---------------------------------------------------------------------------


@dataclass
class CmdResult:
    """Minimal subprocess result: returncode + stdout (+ stderr)."""

    returncode: int
    stdout: str
    stderr: str = ""


RunCmd = Callable[[list[str]], CmdResult]


def _run_cmd(cmd: list[str]) -> CmdResult:
    """Default command runner. Never raises — errors become returncode != 0.

    Locale + pager pinned so output stays plain English regardless of host
    environment (mirrors unit_liveness_sweeper.py).
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            env={
                **os.environ,
                "LC_ALL": "C",
                "LANG": "C",
                "SYSTEMD_COLORS": "0",
                "SYSTEMD_PAGER": "",
            },
        )
        return CmdResult(proc.returncode, proc.stdout or "", proc.stderr or "")
    except FileNotFoundError:
        return CmdResult(127, "", "systemctl not found")
    except subprocess.TimeoutExpired:
        return CmdResult(124, "", f"timed out: {' '.join(cmd)}")
    except Exception as exc:  # noqa: BLE001 — SAFETY: the alert must never crash on a probe
        return CmdResult(1, "", f"{type(exc).__name__}: {exc}")


def _status_cmd(unit: str, *, user: bool) -> list[str]:
    return [
        "systemctl",
        *(["--user"] if user else []),
        "status",
        unit,
        "-n",
        str(JOURNAL_LINES),
        "--no-pager",
    ]


def gather_status(unit: str, run_cmd: RunCmd = _run_cmd, *, user: bool = False) -> tuple[str, str]:
    """Return ``(scope, status_text)`` for the failed unit.

    ``user=True`` (the user-scope template passes ``--user``) queries the
    user manager only. Otherwise the system manager is tried first, falling
    back to the user manager when the unit is unknown there (rc=4) or the
    query produced nothing. Whatever text was gathered — including a
    stderr-only or empty result — is returned; the alert fires regardless.
    """
    if user:
        res = run_cmd(_status_cmd(unit, user=True))
        return "user", res.stdout or res.stderr

    res = run_cmd(_status_cmd(unit, user=False))
    if res.returncode != _RC_NO_SUCH_UNIT and (res.stdout or "").strip():
        return "system", res.stdout
    # Unknown at system scope (or nothing came back) — try the user manager.
    ures = run_cmd(_status_cmd(unit, user=True))
    if (ures.stdout or "").strip():
        return "user", ures.stdout
    # Neither scope produced output — alert with whatever we got anyway.
    return "system", res.stdout or res.stderr or ures.stderr


# ---------------------------------------------------------------------------
# Notify (pattern copied from unit_liveness_sweeper.py::_default_notify)
# ---------------------------------------------------------------------------

# notify(message, details, severity) -> bool (True only when delivered)
Notify = Callable[[str, dict[str, Any], str], bool]


def _default_notify(message: str, details: dict[str, Any], severity: str) -> bool:
    """Fire the webhook; return True only when a real alert was dispatched."""
    try:
        from sibyl.monitoring.webhooks import WebhookNotifier, channel_for_severity

        notifier = WebhookNotifier.from_env()
        cfg = notifier.config
        has_channel = bool(
            channel_for_severity(severity) and os.environ.get("SLACK_BOT_TOKEN", "").strip()
        )
        if not getattr(cfg, "enabled", False) or not (cfg.urls or has_channel):
            # An OnFailure handler that "fires" into an unconfigured notifier
            # is the exact silence it exists to prevent — say so loudly.
            logger.error(
                "webhook notifier unconfigured (enabled=%s urls=%d channel=%s) — "
                "unit-failure alert CANNOT be delivered: %s",
                getattr(cfg, "enabled", False),
                len(cfg.urls),
                has_channel,
                message,
            )
            return False
        # Event type "system" is in ALL_EVENT_TYPES so the notifier's
        # notify_events filter passes it; severity carries the routing.
        return bool(notifier.notify_sync("system", message, details=details, severity=severity))
    except Exception:  # noqa: BLE001 — SAFETY: alerting is best-effort, never fatal
        logger.warning("unit-failure webhook failed", exc_info=True)
        return False


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def run_once(
    unit: str,
    *,
    user: bool = False,
    run_cmd: RunCmd = _run_cmd,
    notify: Notify | None = None,
) -> int:
    """Gather status + fire the alert. Never raises; always returns 0."""
    notify = notify or _default_notify
    try:
        scope, status_text = gather_status(unit, run_cmd, user=user)
        details = {
            "unit": unit,
            "scope": scope,
            "status": (status_text or "").strip()[:MAX_DETAIL_CHARS],
        }
        delivered = notify(f"UNIT FAILED: {unit}", details, "critical")
        if delivered:
            logger.info("unit-failure alert delivered for %s (%s scope)", unit, scope)
        else:
            logger.error("unit-failure alert NOT delivered for %s (%s scope)", unit, scope)
    except Exception:  # noqa: BLE001 — SAFETY: a crash-looping alert helper is pure noise
        logger.error("unit_failure_alert crashed for %s — swallowed", unit, exc_info=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(description="Fire a webhook alert for a failed unit.")
        parser.add_argument("unit", help="failed unit name (the OnFailure %%n instance)")
        parser.add_argument(
            "--user",
            action="store_true",
            help="query the user systemd manager (set by the user-scope template)",
        )
        args = parser.parse_args(argv)
        return run_once(args.unit, user=args.user)
    except SystemExit:
        # argparse exits 2 on bad usage — even that must not fail the unit.
        logger.error("unit_failure_alert invoked with bad arguments: %r", argv or sys.argv[1:])
        return 0
    except Exception:  # noqa: BLE001 — SAFETY: never raise, exit 0 always
        logger.error("unit_failure_alert top-level crash — swallowed", exc_info=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())

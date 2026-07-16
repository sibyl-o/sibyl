#!/usr/bin/env python3
"""Instant unit-failure alert — the ``OnFailure=sibyl-alert@%N.service`` target.

The 2026-07 liveness audit found ZERO ``OnFailure=`` directives across the
~460-unit fleet — systemd itself could never page anyone. The 15-min
``scripts/unit_liveness_sweeper.py`` (PR #1372) covers the BROAD gap; this
script is the systemd-native INSTANT path for the curated critical set that
carries ``OnFailure=sibyl-alert@%N.service`` (both scopes have a template:
``deploy/systemd/sibyl-alert@.service`` and
``deploy/systemd-user/sibyl-alert@.service`` — OnFailure can only reference
units in the SAME scope).

Usage::

    unit_failure_alert.py [--user] <unit-name>

``%N`` strips the type suffix, so the instance arriving here is a BARE name
(``sibyl-borg-backup``, not ``sibyl-borg-backup.service``) — that is fine:
``systemctl status`` appends ``.service`` by default when the name carries
no suffix. Full unit names are accepted too.

Scope: with ``--user`` (passed by the user-scope template) only the user
manager is queried. Without it, the system manager is tried first and the
user manager is the fallback when the unit is unknown at system scope.

Gathers ``systemctl [--user] status <unit> -n 15 --no-pager`` (a 15-line
journal tail rides along in status output) and fires the webhook notifier
with event type "system" at critical severity. When the notifier is
unconfigured it logs a LOUD error (an alerter that cannot deliver is the
exact silence this unit exists to prevent) — same pattern as
``scripts/unit_liveness_sweeper.py::_default_notify``.

Cooldown: every wired unit is a timer-fired oneshot, so a persistently
failing unit would otherwise page at its timer cadence (paper-watchdog =
every 10 min). A per-unit cooldown (``SIBYL_UNIT_ALERT_COOLDOWN_S``,
default 1800s) suppresses repeats: state is the mtime of
``/tmp/sibyl-alert-cooldown/<sanitized-unit>`` (tmpfs — a reboot clearing
cooldowns is acceptable). The stamp is written ONLY on successful delivery,
so a failed send retries on the next failure. Fail-open: a broken cooldown
check alerts anyway — suppression must never be the default failure mode.

Fail-soft: NEVER raises and ALWAYS exits 0 — an alert helper that fails
hard would itself land in ``systemctl --failed`` and crash-loop into noise.
Malformed/empty status output still alerts with whatever was gathered.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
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

# Per-unit re-alert cooldown: all wired units are timer-fired oneshots, so
# a persistently failing unit would otherwise page at its timer cadence.
COOLDOWN_SECONDS = int(os.environ.get("SIBYL_UNIT_ALERT_COOLDOWN_S", "1800"))

# Cooldown state = mtime of one file per unit. tmpfs is deliberate: a
# reboot clearing every cooldown (one extra page each) is acceptable.
COOLDOWN_DIR = Path(os.environ.get("SIBYL_UNIT_ALERT_COOLDOWN_DIR", "/tmp/sibyl-alert-cooldown"))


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
# Per-unit cooldown (fail-open: any error means "not in cooldown" — a broken
# suppression layer must degrade to extra pages, never to silence)
# ---------------------------------------------------------------------------

_SANITIZE_RE = re.compile(r"[^A-Za-z0-9._@-]")


def _cooldown_path(unit: str, cooldown_dir: Path) -> Path:
    """One stamp file per unit; anything path-hostile is squashed to ``_``."""
    return cooldown_dir / _SANITIZE_RE.sub("_", unit)


def _in_cooldown(unit: str, cooldown_dir: Path, now: float) -> bool:
    """True when this unit's last DELIVERED alert is younger than the cooldown.

    A future mtime (clock skew) or any stat error counts as NOT in cooldown.
    """
    try:
        age = now - _cooldown_path(unit, cooldown_dir).stat().st_mtime
        return 0 <= age < COOLDOWN_SECONDS
    except FileNotFoundError:
        return False
    except Exception:  # noqa: BLE001 — SAFETY: fail-open, alerting wins
        logger.warning("cooldown check failed for %s — alerting anyway", unit, exc_info=True)
        return False


def _stamp_cooldown(unit: str, cooldown_dir: Path) -> None:
    """Record a successful delivery. Called ONLY after the webhook returned
    True, so an undeliverable alert retries on the unit's next failure."""
    try:
        cooldown_dir.mkdir(parents=True, exist_ok=True)
        _cooldown_path(unit, cooldown_dir).touch()  # touch() refreshes mtime
    except Exception:  # noqa: BLE001 — SAFETY: bookkeeping is best-effort
        logger.warning("could not stamp cooldown for %s", unit, exc_info=True)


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
    cooldown_dir: Path | None = None,
    now: float | None = None,
) -> int:
    """Gather status + fire the alert (cooldown-gated). Never raises; always 0."""
    notify = notify or _default_notify
    cooldown_dir = cooldown_dir if cooldown_dir is not None else COOLDOWN_DIR
    try:
        if _in_cooldown(unit, cooldown_dir, now if now is not None else time.time()):
            logger.info("alert_suppressed: %s (cooldown)", unit)
            return 0
        scope, status_text = gather_status(unit, run_cmd, user=user)
        details = {
            "unit": unit,
            "scope": scope,
            "status": (status_text or "").strip()[:MAX_DETAIL_CHARS],
        }
        delivered = notify(f"UNIT FAILED: {unit}", details, "critical")
        if delivered:
            # Stamp ONLY on success — a failed send must retry next failure.
            _stamp_cooldown(unit, cooldown_dir)
            logger.info("unit-failure alert delivered for %s (%s scope)", unit, scope)
        else:
            logger.error("unit-failure alert NOT delivered for %s (%s scope)", unit, scope)
    except Exception:  # noqa: BLE001 — SAFETY: a crash-looping alert helper is pure noise
        logger.error("unit_failure_alert crashed for %s — swallowed", unit, exc_info=True)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(description="Fire a webhook alert for a failed unit.")
        parser.add_argument(
            "unit",
            help="failed unit name — the OnFailure %%N instance (bare, no type suffix;"
            " systemctl appends .service when querying)",
        )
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

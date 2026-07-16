#!/usr/bin/env python3
"""Unit-liveness sweeper — failed units + timer drift + user-manager reachability.

Closes three verified monitoring gaps (2026-07 liveness audit):

1. **Failed units never page.** ~187 timer-fired oneshots that exit nonzero
   land in ``systemctl --failed`` and are only RENDERED (portal Failed Units
   widget via ``monitoring/decision_support.py``); system-scope failures
   never reach any digest. This sweeper checks BOTH scopes and alerts.
2. **System-scope timers have zero stopped-timer detection** — every
   list-timers parser in the repo is ``--user`` (including the weekly
   ``sibyl.auditing.checks.systemd`` audit check, whose cadence-inference
   logic this script reuses rather than re-inventing).
3. **Wholesale user-systemd-manager death kills every user-scope watchdog
   silently** — so this sweeper runs at SYSTEM scope and treats an
   unreachable user manager as a CRITICAL finding of its own, not a crash.

Observe-only: never mutates unit state. Alerting follows
``scripts/paper_daemon_watchdog.py``: transition-based (delta vs the state
file), ~6h re-alert cooldown for persisting findings, one recovery notice
when findings clear, and a LOUD log error when findings exist but the
webhook notifier is unconfigured (an alerter that cannot deliver is the
exact silence it exists to prevent).

Severity: failed unit = critical; stale timer = warning; user manager
unreachable = critical.

State:  ``data/unit_sweeper_state.json``  (alert bookkeeping, delta source)
Status: ``data/unit_sweeper_status.json`` (timestamp + counts + findings —
        for potential future dashboard use; no portal route reads it yet)

Fail-soft: malformed lines and subprocess errors are logged and skipped.
Exit 0 unless the sweep itself couldn't run at all (no systemctl query
succeeded in either scope — e.g. a non-systemd host).
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("unit_liveness_sweeper")

STATE_PATH = Path(os.environ.get("SIBYL_UNIT_SWEEPER_STATE", "data/unit_sweeper_state.json"))
STATUS_PATH = Path(os.environ.get("SIBYL_UNIT_SWEEPER_STATUS", "data/unit_sweeper_status.json"))

# Re-alert cooldown for findings that persist across sweeps (default 6h).
REALERT_SECONDS = int(os.environ.get("SIBYL_UNIT_SWEEPER_REALERT_S", "21600"))

# A timer whose last trigger is younger than this can never be stale,
# whatever its cadence — also short-circuits the per-unit ``systemctl show``
# cadence probe in the (normal) all-healthy case.
TIMER_FLOOR_SECONDS = int(os.environ.get("SIBYL_UNIT_SWEEPER_TIMER_FLOOR_S", "7200"))

# Blanket threshold when cadence can't be inferred (mirrors the weekly audit
# check's 2-day rule in sibyl.auditing.checks.systemd).
UNKNOWN_CADENCE_THRESHOLD_S = 2 * 86400

# Non-sibyl-prefixed units we still monitor when present (unit name stem).
MONITORED_EXTRA_STEMS = frozenset({"ibgateway", "openclaw-gateway"})

USER_MANAGER_KEY = "user_manager:unreachable"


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
    """Default command runner. Never raises — errors become returncode != 0."""
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        return CmdResult(proc.returncode, proc.stdout or "", proc.stderr or "")
    except FileNotFoundError:
        return CmdResult(127, "", "systemctl not found")
    except subprocess.TimeoutExpired:
        return CmdResult(124, "", f"timed out: {' '.join(cmd)}")
    except Exception as exc:  # noqa: BLE001 — SAFETY: the sweep must never crash on a probe
        return CmdResult(1, "", f"{type(exc).__name__}: {exc}")


def _systemctl(user: bool, *args: str) -> list[str]:
    return ["systemctl", *(["--user"] if user else []), *args]


# ---------------------------------------------------------------------------
# Parsers (fail-soft: malformed lines are logged and skipped)
# ---------------------------------------------------------------------------


def _is_monitored(unit: str) -> bool:
    """True for sibyl-* units plus the extra monitored stems (ibgateway…)."""
    if unit.startswith("sibyl-"):
        return True
    return unit.split(".", 1)[0] in MONITORED_EXTRA_STEMS


def parse_failed_units(stdout: str) -> list[str]:
    """Parse ``systemctl --failed --no-legend --plain`` output → unit names.

    Some systemd versions still prefix failed rows with a ``●``/``×`` bullet
    even under ``--plain``; strip any leading non-word junk before splitting.
    """
    units: list[str] = []
    for line in stdout.splitlines():
        stripped = re.sub(r"^[^\w/@.\\-]+", "", line.strip())
        if not stripped:
            continue
        unit = stripped.split()[0]
        if "." not in unit:
            logger.warning("unparseable --failed line skipped: %r", line)
            continue
        units.append(unit)
    return units


_TIMER_UNIT_RE = re.compile(r"(\S+\.timer)")
# PASSED column: "10min ago", "1 day 8h ago", "1 weeks 2 days ago", …
# LEFT uses "left", so the only "ago" phrase on a row belongs to PASSED.
_PASSED_RE = re.compile(r"((?:\d+\s*(?:years?|months?|weeks?|days?|h|min|s)\s*)+ago)\b")


def parse_list_timers(stdout: str) -> list[dict[str, Any]]:
    """Parse ``systemctl list-timers --all --no-legend`` output.

    Returns rows with ``unit`` (the ``*.timer`` name) and ``passed`` (the
    raw PASSED phrase, e.g. ``"1 day 8h ago"``, or None when the timer has
    never fired / the column couldn't be located).
    """
    rows: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        m = _TIMER_UNIT_RE.search(stripped)
        if m is None:
            logger.warning("unparseable list-timers line skipped: %r", line)
            continue
        unit = m.group(1)
        passed_match = _PASSED_RE.search(stripped[: m.start()])
        rows.append(
            {
                "unit": unit,
                "passed": passed_match.group(1) if passed_match else None,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Sweep — the three checks
# ---------------------------------------------------------------------------


def _finding(
    *, key: str, kind: str, scope: str, unit: str | None, severity: str, summary: str
) -> dict[str, Any]:
    return {
        "key": key,
        "kind": kind,
        "scope": scope,
        "unit": unit,
        "severity": severity,
        "summary": summary,
    }


def _failed_unit_findings(stdout: str, scope: str) -> dict[str, dict[str, Any]]:
    findings: dict[str, dict[str, Any]] = {}
    for unit in parse_failed_units(stdout):
        if not _is_monitored(unit):
            continue
        key = f"failed:{scope}:{unit}"
        findings[key] = _finding(
            key=key,
            kind="failed_unit",
            scope=scope,
            unit=unit,
            severity="critical",
            summary=f"{scope}-scope unit {unit} is in failed state",
        )
    return findings


def _stale_timer_findings(run_cmd: RunCmd, *, user: bool) -> tuple[dict[str, dict[str, Any]], bool]:
    """Timer-drift check for one scope. Returns (findings, query_ok)."""
    # Cadence inference is LIFTED from the weekly audit check rather than
    # re-implemented — one heuristic, two consumers.
    from sibyl.auditing.checks.systemd import parse_passed_to_seconds, timer_interval_seconds

    scope = "user" if user else "system"
    res = run_cmd(_systemctl(user, "list-timers", "--all", "--no-legend", "--no-pager"))
    if res.returncode != 0:
        logger.error(
            "systemctl list-timers (%s scope) failed rc=%s: %s",
            scope,
            res.returncode,
            res.stderr.strip()[:200],
        )
        return {}, False

    findings: dict[str, dict[str, Any]] = {}
    for row in parse_list_timers(res.stdout):
        unit = row["unit"]
        if not unit.startswith("sibyl-"):
            continue
        ago_s = parse_passed_to_seconds(row["passed"]) if row["passed"] else None
        if ago_s is None:
            # Never fired (PASSED = "-") or unparseable — can't infer
            # staleness; skip rather than guess.
            logger.debug("timer %s (%s): no parseable last-trigger age", unit, scope)
            continue
        if ago_s < TIMER_FLOOR_SECONDS:
            continue  # fresh whatever the cadence — skip the cadence probe
        cadence_s = timer_interval_seconds(unit, user=user, run_cmd=run_cmd)
        if cadence_s is None:
            threshold_s = UNKNOWN_CADENCE_THRESHOLD_S
        else:
            threshold_s = max(2 * cadence_s, TIMER_FLOOR_SECONDS)
        if ago_s >= threshold_s:
            key = f"stale_timer:{scope}:{unit}"
            findings[key] = _finding(
                key=key,
                kind="stale_timer",
                scope=scope,
                unit=unit,
                severity="warning",
                summary=(
                    f"{scope}-scope timer {unit} last fired {ago_s / 3600:.1f}h ago "
                    f"(threshold {threshold_s / 3600:.1f}h)"
                ),
            )
    return findings, True


def sweep(run_cmd: RunCmd = _run_cmd) -> tuple[dict[str, dict[str, Any]], bool]:
    """Run all three checks. Returns (findings keyed by stable key, ran_any).

    ``ran_any`` is False only when NO systemctl query succeeded in either
    scope (e.g. a non-systemd host) — the "sweep couldn't run at all" case.
    """
    findings: dict[str, dict[str, Any]] = {}
    ran_any = False

    # 1) Failed units — system scope.
    res = run_cmd(_systemctl(False, "--failed", "--no-legend", "--plain", "--no-pager"))
    if res.returncode == 0:
        ran_any = True
        findings.update(_failed_unit_findings(res.stdout, "system"))
    else:
        logger.error(
            "systemctl --failed (system scope) failed rc=%s: %s",
            res.returncode,
            res.stderr.strip()[:200],
        )

    # 2) Failed units — user scope. This call doubles as the user-manager
    #    reachability probe: a dead user manager (no bus / no
    #    XDG_RUNTIME_DIR) is a CRITICAL finding of its own, not a crash.
    ures = run_cmd(_systemctl(True, "--failed", "--no-legend", "--plain", "--no-pager"))
    user_reachable = ures.returncode == 0
    if user_reachable:
        ran_any = True
        findings.update(_failed_unit_findings(ures.stdout, "user"))
    else:
        logger.error(
            "user systemd manager unreachable rc=%s: %s",
            ures.returncode,
            ures.stderr.strip()[:200],
        )
        findings[USER_MANAGER_KEY] = _finding(
            key=USER_MANAGER_KEY,
            kind="user_manager_unreachable",
            scope="user",
            unit=None,
            severity="critical",
            summary=(
                f"user systemd manager unreachable (rc={ures.returncode}): "
                f"{ures.stderr.strip()[:200] or 'no stderr'} — "
                "ALL user-scope watchdogs are dark"
            ),
        )

    # 3) Timer drift — system scope always; user scope only when reachable
    #    (querying a dead manager again would just duplicate the finding).
    sys_timer_findings, sys_timers_ok = _stale_timer_findings(run_cmd, user=False)
    findings.update(sys_timer_findings)
    ran_any = ran_any or sys_timers_ok
    if user_reachable:
        user_timer_findings, user_timers_ok = _stale_timer_findings(run_cmd, user=True)
        findings.update(user_timer_findings)
        ran_any = ran_any or user_timers_ok

    return findings, ran_any


# ---------------------------------------------------------------------------
# Alerting — transition-based, mirrors scripts/paper_daemon_watchdog.py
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
            # An alerter that "fires" into an unconfigured notifier is the
            # exact silence this sweeper exists to prevent — say so loudly.
            logger.error(
                "webhook notifier unconfigured (enabled=%s urls=%d channel=%s) — "
                "unit-liveness alert CANNOT be delivered: %s",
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
        logger.warning("unit-sweeper webhook failed", exc_info=True)
        return False


def _alert_is_due(prev_entry: dict[str, Any] | None, now: datetime) -> bool:
    """New finding, failed prior send, or cooldown expired → due."""
    if prev_entry is None:
        return True
    last = prev_entry.get("last_alert_at")
    if not last:
        return True  # previous send failed/undeliverable — keep trying
    try:
        return (now - datetime.fromisoformat(last)).total_seconds() >= REALERT_SECONDS
    except ValueError:
        return True


def apply_alert_policy(
    current: dict[str, dict[str, Any]],
    prev_state: dict[str, Any],
    now: datetime,
    notify: Notify,
) -> dict[str, Any]:
    """Send new/cooldown alerts + recovery notices; return the new state.

    - NEW findings (not in the previous state) alert immediately.
    - PERSISTING findings re-alert only after ``REALERT_SECONDS``.
    - CLEARED findings get one grouped recovery notice (info severity).
    - ``last_alert_at`` is stamped only on a successful send, so an
      undeliverable alert is retried (loudly) on the next sweep.
    """
    prev_findings: dict[str, Any] = prev_state.get("findings") or {}
    if not isinstance(prev_findings, dict):
        prev_findings = {}

    due = [k for k in sorted(current) if _alert_is_due(prev_findings.get(k), now)]

    alerted: set[str] = set()
    for severity in ("critical", "warning"):
        batch = [k for k in due if current[k]["severity"] == severity]
        if not batch:
            continue
        message = f"Unit liveness: {len(batch)} {severity} finding(s)\n" + "\n".join(
            current[k]["summary"] for k in batch
        )
        if notify(message, {"findings": batch}, severity):
            alerted.update(batch)

    cleared = sorted(set(prev_findings) - set(current))
    if cleared:
        notify(
            "Unit liveness recovered: " + ", ".join(cleared),
            {"cleared": cleared},
            "info",
        )

    now_iso = now.isoformat()
    new_findings: dict[str, Any] = {}
    for key, finding in current.items():
        prev_entry = prev_findings.get(key)
        prev_entry = prev_entry if isinstance(prev_entry, dict) else {}
        new_findings[key] = {
            "kind": finding["kind"],
            "scope": finding["scope"],
            "unit": finding["unit"],
            "severity": finding["severity"],
            "summary": finding["summary"],
            "first_seen": prev_entry.get("first_seen") or now_iso,
            "last_alert_at": now_iso if key in alerted else prev_entry.get("last_alert_at"),
        }
    return {"checked_at": now_iso, "findings": new_findings}


# ---------------------------------------------------------------------------
# State / status files
# ---------------------------------------------------------------------------


def _load_state(path: Path) -> dict[str, Any]:
    try:
        loaded = json.loads(path.read_text())
        return loaded if isinstance(loaded, dict) else {}
    except Exception:  # noqa: BLE001 — SAFETY: missing/corrupt state = fresh start
        return {}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=1) + "\n")
    except Exception:  # noqa: BLE001 — SAFETY: state/status files are advisory only
        logger.warning("could not write %s", path, exc_info=True)


def _build_status(
    findings: dict[str, dict[str, Any]], ran_any: bool, now: datetime
) -> dict[str, Any]:
    kinds = [f["kind"] for f in findings.values()]
    severities = [f["severity"] for f in findings.values()]
    return {
        "checked_at": now.isoformat(),
        "sweep_ok": ran_any,
        "counts": {
            "total": len(findings),
            "critical": severities.count("critical"),
            "warning": severities.count("warning"),
            "failed_units": kinds.count("failed_unit"),
            "stale_timers": kinds.count("stale_timer"),
            "user_manager_unreachable": USER_MANAGER_KEY in findings,
        },
        "findings": [findings[k] for k in sorted(findings)],
    }


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def run_once(
    run_cmd: RunCmd = _run_cmd,
    *,
    state_path: Path | None = None,
    status_path: Path | None = None,
    notify: Notify | None = None,
    now: datetime | None = None,
) -> int:
    state_path = state_path or STATE_PATH
    status_path = status_path or STATUS_PATH
    notify = notify or _default_notify
    now = now or datetime.now(UTC)

    findings, ran_any = sweep(run_cmd)

    new_state = apply_alert_policy(findings, _load_state(state_path), now, notify)
    _write_json(state_path, new_state)
    _write_json(status_path, _build_status(findings, ran_any, now))

    if findings:
        logger.warning("%d finding(s): %s", len(findings), ", ".join(sorted(findings)))
    else:
        logger.info("no findings — all monitored units/timers healthy")

    if not ran_any:
        logger.error("sweep could not run: no systemctl query succeeded in either scope")
        return 1
    return 0


def main() -> int:
    return run_once()


if __name__ == "__main__":
    sys.exit(main())

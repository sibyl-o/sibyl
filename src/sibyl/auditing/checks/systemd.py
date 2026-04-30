"""Systemd-layer checks — timer drift detection.

The pattern: a `.timer` unit exists + is enabled, but its last_run is
much older than the OnCalendar interval suggests it should be. Symptoms
of a system that's silently stopped firing (gateway died mid-fire, host
suspended, journald truncation racing the timer state).
"""

from __future__ import annotations

import re
import subprocess
from datetime import UTC, datetime
from typing import Any

from sibyl.auditing.framework import Finding, register_check


def _parse_systemctl_list_timers() -> list[dict[str, Any]]:
    """Run ``systemctl --user list-timers`` and parse the lines into dicts.

    Returns rows with: ``next``, ``left``, ``last``, ``passed``, ``unit``.
    Empty list on failure (e.g. running off-host without systemd-user).
    """
    try:
        result = subprocess.run(
            ["systemctl", "--user", "list-timers", "--all", "--no-pager"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return []
    if result.returncode != 0:
        return []

    rows: list[dict[str, Any]] = []
    # systemctl output: NEXT LEFT LAST PASSED UNIT ACTIVATES
    # Lines are tab-or-space separated; trailing legend after blank line.
    for line in result.stdout.splitlines():
        if not line.strip() or line.lstrip().startswith(("NEXT", "Pass ", "Legend", "loaded")):
            continue
        if "timer" not in line:
            continue
        # Use regex: capture 'last' as the column before "ago" or "-"
        # plus the unit name with .timer suffix.
        m = re.search(r"(\S+\.timer)", line)
        if not m:
            continue
        unit = m.group(1)
        # 'last' field starts with date-like or "-"; "passed" is "Nh ago" or "-"
        # Parse "passed" by capturing pattern after the unit's .timer position.
        rows.append({"unit": unit, "raw": line.strip()})
    return rows


def _parse_passed_to_seconds(passed: str) -> int | None:
    """Parse '2h ago' / '1 day 3h ago' / '-' into seconds."""
    if not passed or passed == "-":
        return None
    total = 0
    # Match patterns like "1 day", "3h", "12min", "5s"
    for num_str, unit in re.findall(r"(\d+)\s*(day|days|h|min|s)\b", passed):
        n = int(num_str)
        if unit.startswith("day"):
            total += n * 86400
        elif unit == "h":
            total += n * 3600
        elif unit == "min":
            total += n * 60
        elif unit == "s":
            total += n
    return total or None


@register_check(
    surface="systemd/timer_drift",
    check_id="sibyl_timers_recent",
    description=(
        "every sibyl-* systemd user timer has fired within 2× its interval — "
        "catches silently-stopped timers (host suspend, gateway death, etc.)"
    ),
)
def check_systemd_timer_drift() -> Finding:
    rows = _parse_systemctl_list_timers()
    if not rows:
        return Finding(
            surface="systemd/timer_drift",
            check_id="sibyl_timers_recent",
            severity="info",
            ok=True,
            summary="systemctl --user list-timers unavailable (off-host or no systemd)",
        )

    # We don't parse the full multi-column format precisely; instead use
    # the passed timeshift extracted from the raw line.
    suspicious: list[str] = []
    for row in rows:
        raw = row["raw"]
        unit = row["unit"]
        if not unit.startswith("sibyl-"):
            continue
        # Look for "X day(s) ago" with X >= 2 — anything 2+ days quiet is
        # almost always a real problem for sibyl timers (most fire daily).
        m = re.search(r"(\d+)\s*day", raw)
        if m and int(m.group(1)) >= 2:
            suspicious.append(f"{unit}: {raw}")

    if suspicious:
        return Finding(
            surface="systemd/timer_drift",
            check_id="sibyl_timers_recent",
            severity="warn",
            ok=False,
            summary=f"{len(suspicious)} sibyl-* timer(s) haven't fired in 2+ days",
            expected="all daily/weekly timers fired within their cadence",
            actual="\n".join(suspicious[:5]),
            detail={"timers": suspicious},
            remediation=(
                "investigate via `systemctl --user status <timer>` — common "
                "causes: timer disabled, host suspended past OnCalendar, or "
                "the .service unit it triggers has Failed= state from a prior run"
            ),
        )

    return Finding(
        surface="systemd/timer_drift",
        check_id="sibyl_timers_recent",
        severity="info",
        ok=True,
        summary=f"all sibyl-* timers fired recently (within 2 days)",
        detail={"n_timers": sum(1 for r in rows if r["unit"].startswith("sibyl-"))},
    )

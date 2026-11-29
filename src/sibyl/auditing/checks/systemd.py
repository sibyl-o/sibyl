"""Systemd-layer checks — timer drift detection.

The pattern: a `.timer` unit exists + is enabled, but its last_run is
much older than the OnCalendar interval suggests it should be. Symptoms
of a system that's silently stopped firing (gateway died mid-fire, host
suspended, journald truncation racing the timer state).
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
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
    """Parse '2h ago' / '1 day 3h ago' / '1 weeks 2 days ago' / '-' into seconds.

    systemd's relative-timestamp formatter emits ``N weeks M days`` /
    ``N months`` / ``N years`` for older timestamps, so those units are
    approximated (week=7d, month=30d, year=365d) rather than dropped —
    dropping them silently understated the age of exactly the long-quiet
    timers a drift check exists to catch.
    """
    if not passed or passed == "-":
        return None
    total = 0
    # Match patterns like "1 year", "2 months", "3 weeks", "1 day", "3h", "12min", "5s"
    for num_str, unit in re.findall(r"(\d+)\s*(years?|months?|weeks?|days?|h|min|s)\b", passed):
        n = int(num_str)
        if unit.startswith("year"):
            total += n * 365 * 86400
        elif unit.startswith("month"):
            total += n * 30 * 86400
        elif unit.startswith("week"):
            total += n * 7 * 86400
        elif unit.startswith("day"):
            total += n * 86400
        elif unit == "h":
            total += n * 3600
        elif unit == "min":
            total += n * 60
        elif unit == "s":
            total += n
    return total or None


def _timer_interval_seconds(
    unit: str,
    *,
    user: bool = True,
    run_cmd: Callable[[list[str]], Any] | None = None,
) -> int | None:
    """Read systemctl show ``OnCalendar`` for a timer; return the typical
    interval in seconds.

    Heuristic-only — doesn't simulate the calendar grammar. Recognises:
      - ``daily``, ``hourly``, ``weekly``, ``monthly``, ``yearly`` keywords
      - ``*-*-08..14`` (a day-of-month RANGE) → monthly, checked before the
        weekday rule: ``Sun *-*-08..14 04:00`` is the second Sunday of the month,
        not a weekly timer; ``*-*-01,15`` (a LIST of days) → 30 days / entries
      - ``*-01,04,07,10-01`` (a month LIST) → 365 days / number of months
      - ``Mon``, ``Tue``, ... weekday → weekly
      - ``*-MM-DD HH:MM`` (specific month + day) → yearly (~365d)
      - ``*-*-DD HH:MM`` (specific day-of-month) → monthly (~30d)
      - ``*-*-* HH:MM`` → daily
      - ``*:0/N`` → N-minute interval
    Returns None if it can't tell, in which case the caller should fall
    back to the blanket 2-day rule.

    ``user=False`` queries the system-scope manager (the weekly audit check
    keeps the historical ``--user`` default). ``run_cmd`` injects a command
    runner returning an object with a ``.stdout`` attribute so callers
    (``scripts/unit_liveness_sweeper.py``, tests) can supply fixture output;
    the default path shells out via ``subprocess.run``.
    """
    cmd = ["systemctl", *(["--user"] if user else []), "show", "-p", "TimersCalendar", unit]
    try:
        if run_cmd is not None:
            result = run_cmd(cmd)
        else:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=5,
            )
    except Exception:
        return None
    full = result.stdout
    # systemctl emits `TimersCalendar={ OnCalendar=... ; next_elapse=... }`.
    # The next_elapse half contains a literal "Mon 2026-06-01" date string
    # that used to false-trigger the weekday/weekly branch. Extract just the
    # OnCalendar value so date words can't poison cadence inference.
    m_oncal = re.search(r"OnCalendar=([^;}]+)", full)
    out = m_oncal.group(1) if m_oncal else full
    lower = out.lower()
    # A day-of-month range or list fires about once a month whatever weekday
    # word precedes it. The weekday rule below read the borg restore drills
    # (`Sun *-*-08..14 04:00:00 UTC`, monthly) as weekly, so every drill was
    # "stale" two weeks after it ran.
    m_dom = re.search(r"\*-\*-(\d{1,2}(?:\.\.\d{1,2}|,\d{1,2})[\d.,]*)", out)
    if m_dom:
        days = m_dom.group(1).split(",")
        if all(d.isdigit() for d in days):
            # `*-*-01,15`: one fire per listed day, so a semi-monthly timer is
            # judged against ~15 days, not a month.
            return (30 // len(days)) * 86400
        return 30 * 86400
    # A month list (`*-01,04,07,10-01 03:00:00`, a quarterly job) matched no rule
    # and fell to the caller's blanket 2-day threshold.
    m_months = re.search(r"\*-(\d{1,2}(?:,\d{1,2})+)-\d{1,2}\b", out)
    if m_months:
        return (365 // len(m_months.group(1).split(","))) * 86400
    if "weekly" in lower or any(
        d in lower for d in ("mon ", "tue ", "wed ", "thu ", "fri ", "sat ", "sun ")
    ):
        return 7 * 86400
    # `*-MM-DD HH:MM` — yearly (e.g. `*-01-01 00:00` for a New Year timer).
    # Must come BEFORE monthly so `*-*-DD` doesn't shadow `*-MM-DD`.
    if "yearly" in lower or re.search(r"\*-\d{2}-\d{2}\s+\d", out):
        return 365 * 86400
    # `*-*-DD HH:MM` — monthly-on-Nth (e.g. equities-rebalance fires
    # `*-*-01 14:35`). MUST come BEFORE the daily ``\*-\*-\*`` check so
    # the daily regex doesn't shadow it. Without this branch, monthly
    # timers fell through to ``interval_s = None`` and the caller's
    # blanket 2-day rule false-positive'd them after 3+ days.
    if "monthly" in lower or re.search(r"\*-\*-\d{2}\s+\d", out):
        return 30 * 86400
    if "daily" in lower or re.search(r"\*-\*-\*\s+\d", out):
        return 86400
    if "hourly" in lower or re.search(r"\*-\*-\*\s+\*:\d", out):
        return 3600
    m = re.search(r"\*:\s*0?/(\d+)", out)
    if m:
        return int(m.group(1)) * 60
    return None


def _show_properties(
    unit: str,
    props: tuple[str, ...],
    *,
    user: bool,
    run_cmd: Callable[[list[str]], Any] | None,
) -> dict[str, str]:
    cmd = ["systemctl", *(["--user"] if user else []), "show"]
    for prop in props:
        cmd += ["-p", prop]
    cmd.append(unit)
    try:
        if run_cmd is not None:
            result = run_cmd(cmd)
        else:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except Exception:
        return {}
    if getattr(result, "returncode", 0) != 0:
        return {}
    out: dict[str, str] = {}
    for line in (result.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep and key in props:
            out[key] = value.strip()
    return out


def _timer_activates_running_daemon(
    unit: str,
    *,
    user: bool = True,
    run_cmd: Callable[[list[str]], Any] | None = None,
) -> bool:
    """True when ``unit`` (a timer) triggers a ``Restart=always`` daemon that is
    running now, so the timer's age measures the daemon's uptime.

    systemd holds a timer in its ``running`` state while the unit it started is
    active, and re-arms it only when that unit deactivates. A timer that kicks a
    long-running daemon at boot (``sibyl-memory-pressure.timer``:
    ``OnBootSec=1m`` + ``OnUnitInactiveSec=5m``; ``sibyl-paper-futures.timer``,
    whose ``OnCalendar`` shows ``next_elapse=(null)`` on gmk while the daemon
    runs) therefore never fires again while the daemon is healthy, and its
    "last fired" age grows with uptime. Such a timer is not stale; it has
    nothing to do.

    Narrow on purpose: the service must be ``Restart=always`` AND
    ``active (running)``. A oneshot mid-run is ``activating``, and a
    ``RemainAfterExit=`` oneshot is ``active (exited)``: a timer stuck behind
    either is a real stall and stays judged. Any read failure answers False
    (judge the timer as before).
    """
    target = _show_properties(unit, ("Unit",), user=user, run_cmd=run_cmd).get("Unit")
    if not target:
        return False
    svc = _show_properties(
        target, ("ActiveState", "SubState", "Restart"), user=user, run_cmd=run_cmd
    )
    return (
        svc.get("ActiveState") == "active"
        and svc.get("SubState") == "running"
        and svc.get("Restart") == "always"
    )


@register_check(
    surface="systemd/timer_drift",
    check_id="sibyl_timers_recent",
    description=(
        "every sibyl-* systemd user timer has fired within 2× its OnCalendar "
        "interval — catches silently-stopped timers without false-positiving "
        "on weekly/monthly cadence."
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

    suspicious: list[str] = []
    for row in rows:
        raw = row["raw"]
        unit = row["unit"]
        if not unit.startswith("sibyl-"):
            continue

        # Extract age in days from the raw line if present.
        m_days = re.search(r"(\d+)\s*day", raw)
        age_days = int(m_days.group(1)) if m_days else 0

        if age_days < 2:
            continue  # Even a daily timer 1 day quiet is fine.

        # Get the timer's interval; if weekly/monthly, age_days within
        # 2x interval is normal. Threshold = 2 * interval_days.
        interval_s = _timer_interval_seconds(unit)
        if interval_s is None:
            # Can't tell the cadence — fall back to 2-day rule.
            threshold_days = 2
        else:
            threshold_days = max(2, int(2 * interval_s / 86400))

        if age_days >= threshold_days and not _timer_activates_running_daemon(unit):
            suspicious.append(f"{unit} (quiet {age_days}d, threshold {threshold_days}d)")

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
        summary="all sibyl-* timers fired recently (within 2 days)",
        detail={"n_timers": sum(1 for r in rows if r["unit"].startswith("sibyl-"))},
    )


# ---------------------------------------------------------------------------
# Public aliases — ``scripts/unit_liveness_sweeper.py`` lifts the cadence-
# inference + passed-age parsing rather than re-inventing them. The private
# names stay canonical (existing tests import them); these are the supported
# cross-module entry points.
# ---------------------------------------------------------------------------

parse_passed_to_seconds = _parse_passed_to_seconds
timer_interval_seconds = _timer_interval_seconds
timer_activates_running_daemon = _timer_activates_running_daemon

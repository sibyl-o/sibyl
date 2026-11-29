"""P1-8 (postmortem 2026-05-13, action item 8): the ibgateway daily
pre-restart timer.

Locks the fix shipped in PR #136. IB Gateway's mandatory daily exit is
~03:44 UTC; left to its own `Restart=` policy a clean exit (status=0)
slips through and the gateway stays down until an operator notices — one
of the three latent fragilities behind the 2026-05-13 multi-domain
outage. The timer fires a *controlled* restart ~30 min ahead, and
`Persistent=true` means a host that was down at 03:14 still restarts the
gateway at next boot.

Parse-only: this NEVER starts the unit. It guards the unit-file contract
so a future edit can't silently drop the schedule or the persistence
(the postmortem's P2-D ask: cover P1-5/P1-6/P1-8 once they land in code).
"""

from __future__ import annotations

import configparser
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd-user"
TIMER = UNIT_DIR / "sibyl-ibgateway-pre-restart.timer"
SERVICE = UNIT_DIR / "sibyl-ibgateway-pre-restart.service"


def _parse(path: Path) -> configparser.ConfigParser:
    # systemd units are INI-ish; disable interpolation (values contain no
    # %-escapes here but ExecStart lines elsewhere do) and preserve the
    # CamelCase option names systemd requires.
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment]
    cp.read_string(path.read_text())
    return cp


def test_timer_and_service_exist() -> None:
    assert TIMER.is_file(), f"{TIMER} missing — P1-8 fix (PR #136) not present"
    assert SERVICE.is_file(), f"{SERVICE} missing — timer has nothing to fire"


def test_timer_fires_before_ib_daily_exit() -> None:
    """OnCalendar must land ahead of IB's ~03:44 UTC mandatory exit."""
    oncalendar = _parse(TIMER)["Timer"]["OnCalendar"]
    assert "03:14" in oncalendar, f"expected the 03:14 pre-exit slot, got {oncalendar!r}"
    assert oncalendar.strip().endswith("UTC"), "OnCalendar must pin UTC (IB's exit is UTC-anchored)"


def test_timer_is_persistent_across_missed_fires() -> None:
    """Persistent=true → a host down at 03:14 restarts the gateway at next
    boot instead of waiting a full day (the boot-race protection class)."""
    assert _parse(TIMER)["Timer"]["Persistent"].strip().lower() == "true"


def test_timer_installs_into_timers_target() -> None:
    assert _parse(TIMER)["Install"]["WantedBy"].strip() == "timers.target"


def test_service_restarts_ibgateway() -> None:
    """The fired service must restart ibgateway.service (not stop/start it,
    which would couple the units' state — see the unit's own comment)."""
    execstart = _parse(SERVICE)["Service"]["ExecStart"]
    assert "restart" in execstart
    assert "ibgateway.service" in execstart


def test_saturday_guard_escapes_the_weekday_format() -> None:
    """systemd expands `%u` to the user name before bash runs, so `date +%u`
    must be written `date +%%u`. Unescaped, the guard compared "sibyl" to 6,
    errored, and skipped the restart every day (seen 2026-11-28)."""
    text = SERVICE.read_text()
    conditions = [
        ln for ln in text.splitlines() if ln.startswith("ExecCondition=") and "date" in ln
    ]
    assert len(conditions) == 1, conditions
    assert "date -u +%%u" in conditions[0]
    assert "+%u" not in conditions[0].replace("%%u", "")

"""The straddle tripwire's user units (#2436): when it runs relative to the weather
round, and that it runs read-only through the paging wrapper."""

from __future__ import annotations

import re
from datetime import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
UNITS = REPO_ROOT / "deploy" / "systemd-user"
SERVICE = (UNITS / "sibyl-weather-straddle.service").read_text()
TIMER = (UNITS / "sibyl-weather-straddle.timer").read_text()
ROUND_TIMER = (UNITS / "sibyl-tournament-round@.timer").read_text()


def _values(text: str, key: str) -> list[str]:
    return re.findall(rf"^{key}=(.*)$", text, re.M)


def _local(spec: str) -> tuple[str, time, str]:
    day, _date, clock, zone = spec.split()
    return day, time.fromisoformat(clock), zone


def test_the_timer_runs_sunday_evening_before_the_round_and_after_it():
    """Sun 20:00 (time to act), Mon 01:30 (an hour before the earliest fire, 02:30),
    Mon 04:00 (after the latest fire, 03:00, plus the as_of slack: the post-hoc half
    names a split across the round that just ran)."""
    specs = [_local(v) for v in _values(TIMER, "OnCalendar")]
    assert specs == [
        ("Sun", time(20, 0), "America/New_York"),
        ("Mon", time(1, 30), "America/New_York"),
        ("Mon", time(4, 0), "America/New_York"),
    ]
    (round_spec,) = _values(ROUND_TIMER, "OnCalendar")
    round_day, round_start, round_zone = _local(round_spec)
    (delay,) = _values(ROUND_TIMER, "RandomizedDelaySec")
    assert (round_day, round_zone) == ("Mon", "America/New_York")
    assert specs[1][1] < round_start  # the pre-round check lands before the earliest fire
    latest = round_start.hour * 60 + round_start.minute + int(delay) // 60 + 5
    assert specs[2][1].hour * 60 + specs[2][1].minute > latest
    assert _values(TIMER, "Persistent") == ["true"]
    assert _values(TIMER, "Unit") == ["sibyl-weather-straddle.service"]


def test_the_service_runs_the_paging_wrapper_read_only():
    (exec_start,) = _values(SERVICE, "ExecStart")
    assert exec_start.endswith("scripts/weather_straddle_check.py")
    assert "PGOPTIONS=-c default_transaction_read_only=on" in " ".join(
        _values(SERVICE, "Environment")
    )
    assert _values(SERVICE, "EnvironmentFile") == ["/etc/sibyl/env"]
    assert _values(SERVICE, "Type") == ["oneshot"]
    # 42 = detected (the page already went), 0 = clean; 1 = broken, never blessed.
    assert _values(SERVICE, "SuccessExitStatus") == ["0 42"]
    assert _values(SERVICE, "WorkingDirectory") == ["/home/sibyl/sibyl"]

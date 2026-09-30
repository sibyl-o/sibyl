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


def _environment(text: str) -> dict[str, str]:
    """Every Environment= assignment as systemd splits it: shell-like words, each one
    ``NAME=value`` (an unquoted value with a space becomes two assignments)."""
    import shlex

    env: dict[str, str] = {}
    for value in _values(text, "Environment"):
        for word in shlex.split(value):
            name, _, val = word.partition("=")
            env[name] = val
    return env


def test_the_service_runs_the_paging_wrapper():
    (exec_start,) = _values(SERVICE, "ExecStart")
    assert exec_start.endswith("scripts/weather_straddle_check.py")
    assert _values(SERVICE, "EnvironmentFile") == ["/etc/sibyl/env"]
    assert _values(SERVICE, "Type") == ["oneshot"]
    # 42 = detected and paged, 0 = clean; 1 = broken (or a page undelivered), never blessed.
    assert _values(SERVICE, "SuccessExitStatus") == ["0 42"]
    assert _values(SERVICE, "WorkingDirectory") == ["/home/sibyl/sibyl"]


def test_the_service_sets_no_process_wide_read_only():
    """The probe's reads run in its own READ ONLY transaction. A unit-wide
    default_transaction_read_only would also refuse the page's incident record (the
    notifier writes it in its own transaction; READ ONLY is transaction-scoped, and the
    pool may hand the notifier the probe's connection); unquoted, systemd even splits it
    into PGOPTIONS=-c plus a stray assignment (tau measured it on gmk, 2026-09-30)."""
    env = _environment(SERVICE)
    assert "PGOPTIONS" not in env and "default_transaction_read_only" not in " ".join(env)


def test_the_environment_parser_sees_systemds_split():
    """The parser above is not vacuous: the unquoted form splits, the quoted one does not."""
    assert _environment("Environment=PGOPTIONS=-c default_transaction_read_only=on\n") == {
        "PGOPTIONS": "-c",
        "default_transaction_read_only": "on",
    }
    assert _environment('Environment="PGOPTIONS=-c default_transaction_read_only=on"\n') == {
        "PGOPTIONS": "-c default_transaction_read_only=on"
    }


def test_the_service_is_timer_triggered_only():
    """No [Install]: the service is never started at login. The Persistent timer's
    catch-up can still fire it at boot; the pg_isready wait below holds that run."""
    assert not re.search(r"^\[Install\]", SERVICE, re.M)


def test_the_service_waits_for_postgres_before_the_probe():
    """The timer is Persistent: a run missed while the host was down fires at boot, which
    can precede Postgres. The wait comes before the probe, as the reconciler's does."""
    pre = _values(SERVICE, "ExecStartPre")
    assert pre and "pg_isready -h 127.0.0.1 -p 5432" in pre[0]
    reconciler = (UNITS / "sibyl-settlement-reconciler.service").read_text()
    assert pre[0] in _values(reconciler, "ExecStartPre")

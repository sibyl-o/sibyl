"""Tests for sibyl.auditing.checks.systemd timer-cadence inference."""

from __future__ import annotations

from unittest.mock import patch

from sibyl.auditing.checks.systemd import _timer_interval_seconds


class _MockResult:
    """Minimal stand-in for subprocess.CompletedProcess."""

    def __init__(self, stdout: str) -> None:
        self.stdout = stdout


def _mock_show(timers_calendar: str) -> _MockResult:
    return _MockResult(f"TimersCalendar={{ {timers_calendar} }}\n")


def test_monthly_on_nth_recognised() -> None:
    """sibyl-equities-rebalance fires `*-*-01 14:35:00` — was misdetected and
    fell through to the blanket 2-day threshold, causing a false-positive
    ``timer_drift`` warn after 3+ days. Should now read as monthly (~30d)."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show(
            "OnCalendar=*-*-01 14:35:00 ; next_elapse=Mon 2026-06-01 14:35:00 EDT"
        ),
    ):
        assert _timer_interval_seconds("sibyl-equities-rebalance.timer") == 30 * 86400


def test_yearly_on_specific_month_day() -> None:
    """`*-01-01 00:00:00` should be inferred as yearly (~365d). Yearly must
    match BEFORE monthly because `*-MM-DD` is a strict subset of `*-*-DD`."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=*-01-01 00:00:00"),
    ):
        assert _timer_interval_seconds("sibyl-fake-yearly.timer") == 365 * 86400


def test_daily_still_recognised() -> None:
    """Sanity: existing daily inference path still works after monthly
    insertion. The monthly regex `\\*-\\*-\\d{2}` must not match `*-*-*`."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=*-*-* 03:14:00"),
    ):
        assert _timer_interval_seconds("sibyl-fake-daily.timer") == 86400


def test_weekly_via_weekday_token() -> None:
    """Weekly path via `Mon`..`Sun` token still works."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=Mon 09:00:00"),
    ):
        assert _timer_interval_seconds("sibyl-fake-weekly.timer") == 7 * 86400


def test_minute_interval() -> None:
    """`*:0/10` → 10 minutes (600s)."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=*:0/10"),
    ):
        assert _timer_interval_seconds("sibyl-fake-10min.timer") == 600


def test_subprocess_failure_returns_none() -> None:
    """A subprocess error (off-host) returns None so caller falls back to
    the blanket 2-day rule."""

    def _raise(*a: object, **kw: object) -> None:
        raise OSError("no systemd here")

    with patch("sibyl.auditing.checks.systemd.subprocess.run", side_effect=_raise):
        assert _timer_interval_seconds("x.timer") is None


def test_unknown_grammar_returns_none() -> None:
    """A calendar spec we can't classify yields None."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_MockResult("TimersCalendar={}\n"),
    ):
        assert _timer_interval_seconds("x.timer") is None


def test_day_of_month_range_with_weekday_is_monthly() -> None:
    """`Sun *-*-08..14 04:00:00 UTC` is the SECOND SUNDAY of the month (the borg
    restore drills). The weekday rule read "sun " first and called it weekly,
    so each drill was flagged stale two weeks after it ran."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show(
            "OnCalendar=Sun *-*-08..14 04:00:00 UTC ; next_elapse=Sun 2026-12-13 04:00:00 UTC"
        ),
    ):
        assert _timer_interval_seconds("sibyl-borg-restore-drill.timer") == 30 * 86400


def test_day_of_month_list_counts_its_entries() -> None:
    """`*-*-01,15` fires twice a month: a 60-day (2 x monthly) threshold would let
    a dead semi-monthly timer go unflagged for four of its cycles."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=*-*-01,15 06:00:00"),
    ):
        assert _timer_interval_seconds("x.timer") == 15 * 86400


def test_month_list_is_a_fraction_of_a_year() -> None:
    """`*-01,04,07,10-01 03:00:00` (quarterly) matched no rule and fell to the
    blanket 2-day threshold."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=*-01,04,07,10-01 03:00:00 America/New_York"),
    ):
        assert _timer_interval_seconds("sibyl-equities-revalidate.timer") == 91 * 86400


def test_plain_weekday_daily_spec_still_weekly() -> None:
    """The range rule must not swallow a `*-*-*` daily date field."""
    with patch(
        "sibyl.auditing.checks.systemd.subprocess.run",
        return_value=_mock_show("OnCalendar=Sun *-*-* 06:00:00 UTC"),
    ):
        assert _timer_interval_seconds("x.timer") == 7 * 86400


class _Cmd:
    def __init__(self, returncode: int, stdout: str) -> None:
        self.returncode = returncode
        self.stdout = stdout


def _runner(props: dict[str, str], *, unit: str = "sibyl-memory-pressure.service"):
    calls: list[list[str]] = []

    def run(cmd: list[str]) -> _Cmd:
        calls.append(cmd)
        if "Unit" in cmd:
            return _Cmd(0, f"Unit={unit}\n")
        return _Cmd(0, "".join(f"{k}={v}\n" for k, v in props.items()))

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_running_restart_always_daemon_is_recognised() -> None:
    from sibyl.auditing.checks.systemd import timer_activates_running_daemon

    run = _runner({"ActiveState": "active", "SubState": "running", "Restart": "always"})
    assert timer_activates_running_daemon("sibyl-memory-pressure.timer", user=True, run_cmd=run)
    # The service probe asks about the timer's Unit=, in the same scope.
    assert run.calls[1][:2] == ["systemctl", "--user"]
    assert run.calls[1][-1] == "sibyl-memory-pressure.service"


def test_daemon_probe_is_narrow() -> None:
    from sibyl.auditing.checks.systemd import timer_activates_running_daemon

    for props in (
        {"ActiveState": "active", "SubState": "exited", "Restart": "always"},
        {"ActiveState": "activating", "SubState": "start", "Restart": "always"},
        {"ActiveState": "active", "SubState": "running", "Restart": "on-failure"},
        {"ActiveState": "inactive", "SubState": "dead", "Restart": "always"},
        {},
    ):
        assert not timer_activates_running_daemon("t.timer", run_cmd=_runner(props)), props


def test_daemon_probe_read_failure_answers_false() -> None:
    from sibyl.auditing.checks.systemd import timer_activates_running_daemon

    def boom(cmd: list[str]) -> _Cmd:
        raise OSError("no systemd")

    assert not timer_activates_running_daemon("t.timer", run_cmd=boom)
    assert not timer_activates_running_daemon("t.timer", run_cmd=lambda c: _Cmd(1, ""))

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

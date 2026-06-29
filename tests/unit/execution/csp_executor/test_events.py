"""Tests for the event-calendar loaders (FOMC/CPI + earnings IPC)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from sibyl.execution.csp_executor.events import load_earnings_dates, load_market_event_dates


def test_load_market_event_dates_are_dates():
    dates = load_market_event_dates()
    assert isinstance(dates, frozenset)
    assert all(isinstance(d, date) for d in dates)  # datetimes coerced to date


def test_load_earnings_dates_parses_and_skips_bad():
    cal = SimpleNamespace(
        earnings=[
            SimpleNamespace(ticker="AAPL", date="2026-07-20"),
            SimpleNamespace(ticker="AAPL", date="2026-10-30"),
            SimpleNamespace(ticker="MSFT", date="not-a-date"),
        ]
    )
    bridge = SimpleNamespace(read_earnings_calendar=lambda: cal)
    out = load_earnings_dates(bridge)
    assert out["AAPL"] == (date(2026, 7, 20), date(2026, 10, 30))
    assert "MSFT" not in out  # unparseable date dropped, not raised


def test_load_earnings_dates_none_calendar_is_empty():
    bridge = SimpleNamespace(read_earnings_calendar=lambda: None)
    assert load_earnings_dates(bridge) == {}


def test_load_earnings_dates_failsoft_on_raise():
    def _boom():
        raise RuntimeError("ipc down")

    bridge = SimpleNamespace(read_earnings_calendar=_boom)
    assert load_earnings_dates(bridge) == {}  # fail-soft, never blocks the book

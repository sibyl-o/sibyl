"""`/api/trading` ships day-P&L scalars, not bulk pnl_history (deeper Live fix).

PR #955 capped the shipped pnl_history to 2880 samples (~2 MB). This drops it
entirely: the endpoint's only history consumers need (a) the latest sample's ts
(Live book-age) and (b) the day-open equity (portal day-P&L fallback). We compute
both server-side — where the full history already lives — and emit them as
``last_pnl_ts`` + ``day_open_equity_cents`` scalars, then drop pnl_history. Payload
falls to ~KB and the Live page no longer races the visual audit's settle window.

``_day_open_equity_cents`` is a faithful port of portal.js
``App.computeDayPnlCents`` per-book logic: most-recent sample at-or-before the
NY-midnight (04:00 UTC) boundary, ``None`` if that sample is >36 h stale, and an
intraday-start fallback to the first post-boundary sample.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.monitoring.ops_dashboard import (
    _day_open_equity_cents,
    _summarize_trading_pnl_history,
)

# Fixed clock: now is past today's 04:00 UTC boundary, so dayStart = 06-16T04:00Z.
NOW = datetime(2026, 6, 16, 13, 0, 0, tzinfo=UTC)


def _s(hhmm: str, equity: int, *, day: int = 16, key: str = "ts") -> dict:
    return {key: f"2026-06-{day:02d}T{hhmm}:00+00:00", "equity_cents": equity}


def test_day_open_is_most_recent_sample_at_or_before_ny_midnight():
    hist = [_s("03:00", 1000), _s("05:00", 1100), _s("12:00", 1200)]
    assert _day_open_equity_cents(hist, NOW) == 1000  # the 03:00 (pre-04:00) sample


def test_day_open_is_none_when_only_sample_is_stale():
    # Last update 3+ days ago → >36h before dayStart → can't witness today.
    hist = [_s("00:00", 999, day=13)]
    assert _day_open_equity_cents(hist, NOW) is None


def test_day_open_falls_back_to_first_today_sample_for_intraday_start():
    # No pre-04:00 sample (book started intraday) → first post-boundary sample.
    hist = [_s("05:00", 1100), _s("12:00", 1200)]
    assert _day_open_equity_cents(hist, NOW) == 1100


def test_day_open_empty_history_is_none():
    assert _day_open_equity_cents([], NOW) is None


def test_day_open_reads_the_timestamp_key_too():
    # Equities books use `timestamp`; most paper books use `ts`.
    hist = [_s("03:00", 2000, key="timestamp")]
    assert _day_open_equity_cents(hist, NOW) == 2000


def test_summarize_drops_history_and_emits_scalars():
    hist = [_s("03:00", 1000), _s("12:00", 1200)]
    state = {"version": "crypto", "equity_cents": 1200, "pnl_history": hist}
    [out] = _summarize_trading_pnl_history([state], now=NOW)
    assert out["pnl_history"] == []
    assert out["last_pnl_ts"] == "2026-06-16T12:00:00+00:00"
    assert out["day_open_equity_cents"] == 1000
    # The client computes day-P&L as equity_cents - day_open_equity_cents.
    assert out["equity_cents"] - out["day_open_equity_cents"] == 200


def test_summarize_does_not_mutate_input():
    hist = [_s("03:00", 1000), _s("12:00", 1200)]
    state = {"version": "nhl", "equity_cents": 1200, "pnl_history": hist}
    _summarize_trading_pnl_history([state], now=NOW)
    assert len(state["pnl_history"]) == 2  # original untouched
    assert "day_open_equity_cents" not in state


def test_summarize_stale_book_emits_none_day_open_but_keeps_last_ts():
    hist = [_s("00:00", 999, day=13)]
    state = {"version": "weather", "equity_cents": 999, "pnl_history": hist}
    [out] = _summarize_trading_pnl_history([state], now=NOW)
    assert out["day_open_equity_cents"] is None  # client skips it
    assert out["last_pnl_ts"] == "2026-06-13T00:00:00+00:00"  # age still shown

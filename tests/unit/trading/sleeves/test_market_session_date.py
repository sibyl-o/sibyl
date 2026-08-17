"""One US market session must map to exactly ONE session_date.

THE FALSE-PASS PATH THIS CLOSES. `green_session_streak` counts consecutive
business-day-adjacent sessions, and its whole purpose is to stop five runs from
masquerading as five sessions. If the producer derives `session_date` from the
UTC calendar day, that guarantee breaks at the UTC midnight boundary, which
falls at 19:00/20:00 ET — *inside* the US trading day's after-hours window and
well inside the window a daily producer would plausibly run:

    2026-08-17 23:55Z  = 19:55 ET Mon 08-17  -> UTC date 2026-08-17
    2026-08-18 00:05Z  = 20:05 ET Mon 08-17  -> UTC date 2026-08-18

Ten minutes apart, the SAME Monday session, but two different UTC dates. Both
rows are green and the two dates are business-day adjacent, so the streak reads
2 from a single market session. Five such runs inside one evening would clear a
five-session gate and authorize a 30-day measurement window — precisely the
class of phantom evidence this whole rebuild exists to prevent.

So the session date is derived from US/Eastern, never from UTC, and a naive
datetime is REFUSED rather than assumed: guessing a timezone is how the bug
gets back in.

This is deliberately the *calendar* session date, not a trading-hours check.
Whether the market was open is a separate question the producer answers with a
`market_closed` no-trade reason; conflating the two would make a legitimately
closed-day observation unrecordable.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from sibyl.trading.sleeves.producer import (
    MarketSessionError,
    market_session_date,
)


def _z(iso: str) -> datetime:
    return datetime.fromisoformat(iso).replace(tzinfo=UTC)


def test_a_morning_run_maps_to_that_days_session() -> None:
    assert market_session_date(_z("2026-08-18T13:35:00")) == "2026-08-18"


def test_the_UTC_MIDNIGHT_boundary_does_not_split_one_session() -> None:
    """The bug this file exists for. 23:55Z and 00:05Z are ten minutes apart in
    the same Monday evening; the UTC calendar calls them different days."""
    before = market_session_date(_z("2026-08-17T23:55:00"))
    after = market_session_date(_z("2026-08-18T00:05:00"))
    assert before == after == "2026-08-17"


def test_a_run_after_midnight_EASTERN_is_the_next_session() -> None:
    """The boundary that SHOULD advance the date is Eastern midnight, not UTC's.
    04:30Z = 00:30 ET Tuesday."""
    assert market_session_date(_z("2026-08-18T04:30:00")) == "2026-08-18"


def test_the_boundary_is_EASTERN_midnight_to_the_minute() -> None:
    # 03:59Z = 23:59 ET Monday; 04:01Z = 00:01 ET Tuesday (EDT, UTC-4).
    assert market_session_date(_z("2026-08-18T03:59:00")) == "2026-08-17"
    assert market_session_date(_z("2026-08-18T04:01:00")) == "2026-08-18"


def test_the_offset_follows_DST_it_is_not_a_fixed_minus_four() -> None:
    """January is EST (UTC-5), August is EDT (UTC-4). A hardcoded offset gets
    one of these wrong for roughly half the year."""
    # 2026-01-20 04:30Z = 23:30 ET Jan 19 (EST).
    assert market_session_date(_z("2026-01-20T04:30:00")) == "2026-01-19"
    # 2026-08-20 04:30Z = 00:30 ET Aug 20 (EDT).
    assert market_session_date(_z("2026-08-20T04:30:00")) == "2026-08-20"


def test_a_non_UTC_aware_datetime_is_converted_not_rejected() -> None:
    """An aware datetime in any zone is unambiguous, so it is usable."""
    tokyo = timezone(timedelta(hours=9))
    # 2026-08-18 09:00+09:00 = 2026-08-18 00:00Z = 20:00 ET Mon 08-17.
    assert market_session_date(datetime(2026, 8, 18, 9, 0, tzinfo=tokyo)) == "2026-08-17"


def test_a_NAIVE_datetime_is_REFUSED() -> None:
    """Guessing a timezone is exactly how this bug gets back in. A naive
    instant cannot be placed on a session and must not be assumed into one."""
    with pytest.raises(MarketSessionError, match="naive|timezone|aware"):
        market_session_date(datetime(2026, 8, 17, 23, 55))


def test_two_runs_ten_minutes_apart_produce_ONE_session_not_two() -> None:
    """The end-to-end statement of the guarantee, as the streak would see it."""
    from sibyl.trading.sleeves.producer import SessionOutcome, green_session_streak

    runs = [_z("2026-08-17T23:55:00"), _z("2026-08-18T00:05:00")]
    outcomes = [
        SessionOutcome(
            session_date=market_session_date(t),
            arm="a",
            status="filled",
            reason="filled",
            filled_qty=1,
        )
        for t in runs
    ]
    assert {o.session_date for o in outcomes} == {"2026-08-17"}
    assert green_session_streak(outcomes) == 1, "one market session is one session"


def test_the_UTC_naive_alternative_would_have_read_TWO_sessions() -> None:
    """Pins the counterfactual, so a future 'simplification' back to
    `datetime.utcnow().date()` is visibly a regression rather than a tidy-up."""
    from sibyl.trading.sleeves.producer import SessionOutcome, green_session_streak

    runs = [_z("2026-08-17T23:55:00"), _z("2026-08-18T00:05:00")]
    naive = [
        SessionOutcome(
            session_date=t.date().isoformat(),  # the WRONG derivation
            arm="a",
            status="filled",
            reason="filled",
            filled_qty=1,
        )
        for t in runs
    ]
    assert green_session_streak(naive) == 2, (
        "demonstrating the defect: one evening, two counted sessions"
    )

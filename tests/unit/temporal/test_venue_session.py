"""The `venue_session` clock: is the market this domain trades on open today?

Wraps `trading/festina/nyse_calendar.py` for the exchange-traded domains. Kalshi
lists binaries seven days a week, so every Kalshi-routed domain is venue-ACTIVE
daily; crypto is 24/7. This clock is what separates "equities produced nothing
on Saturday" (correct) from "equities produced nothing on Tuesday" (a defect),
and it is the clock that says QUIET for NHL on a summer weekend even though the
venue itself is open — no: for NHL the venue is Kalshi, which IS open, and the
quiet comes from event_coverage. Keeping the two clocks apart is the point.

A closed day's QUIET carries evidence: the calendar KNOWS the next open. That is
what lets a weekend be QUIET rather than UNKNOWN under the compose rule.
"""

from __future__ import annotations

from datetime import date

from sibyl.temporal import Expectation
from sibyl.temporal.venue_session import VenueSessionProvider

SAT = date(2026, 9, 5)
LABOR_DAY = date(2026, 9, 7)
TUE = date(2026, 9, 8)


class TestEquitiesFollowNYSE:
    def test_saturday_is_QUIET_with_the_next_open_as_evidence(self):
        r = VenueSessionProvider().read("equities", SAT)
        assert r.state is Expectation.QUIET
        assert r.coverage_until == TUE, "Mon 2026-09-07 is Labor Day; the next open is Tuesday"
        assert "closed" in r.reason.lower()

    def test_a_trading_day_is_ACTIVE(self):
        r = VenueSessionProvider().read("equities", TUE)
        assert r.state is Expectation.ACTIVE

    def test_the_REAL_calendar_knows_labor_day_2026(self):
        """Wiring test, not logic: the default calendar must know this holiday,
        or every equities book reads ACTIVE-and-silent on a day it was shut."""
        r = VenueSessionProvider().read("equities", LABOR_DAY)
        assert r.state is Expectation.QUIET, (
            "nyse_calendar does not know 2026-09-07 is Labor Day — that is a "
            "finding about the calendar, not this provider"
        )

    def test_futures_follow_the_same_session_calendar(self):
        """ES cash session. Not a separate calendar in phase 1."""
        assert VenueSessionProvider().read("futures", SAT).state is Expectation.QUIET
        assert VenueSessionProvider().read("futures", TUE).state is Expectation.ACTIVE


class TestKalshiDomainsTradeDaily:
    def test_nhl_venue_is_open_on_a_saturday(self):
        """Kalshi is open; that NHL is quiet on this Saturday is event_coverage's
        finding, not this clock's. The two must not be conflated here."""
        r = VenueSessionProvider().read("nhl", SAT)
        assert r.state is Expectation.ACTIVE

    def test_every_kalshi_domain_is_active_daily(self):
        for dom in ("nhl", "mlb", "nfl", "economics", "weather"):
            assert VenueSessionProvider().read(dom, SAT).state is Expectation.ACTIVE, dom

    def test_crypto_is_24_7(self):
        assert VenueSessionProvider().read("crypto", SAT).state is Expectation.ACTIVE
        assert VenueSessionProvider().read("crypto", LABOR_DAY).state is Expectation.ACTIVE


class TestFailClosed:
    def test_an_unknown_domain_is_UNKNOWN(self):
        r = VenueSessionProvider().read("bonds", TUE)
        assert r.state is Expectation.UNKNOWN
        assert "bonds" in r.reason

    def test_a_calendar_exception_is_a_BROKEN_UNKNOWN_reading(self):
        """Round 1 (six legs): this reason — `"NYSE calendar raised …"` —
        contained neither of the harness's substring markers, so a dead
        calendar exited 0. The flag is the contract now."""

        def broken(d: date) -> bool:
            raise RuntimeError("holiday table unreadable")

        r = VenueSessionProvider(is_trading_day=broken).read("equities", TUE)
        assert r.state is Expectation.UNKNOWN
        assert "RuntimeError" in r.reason
        assert r.broken is True

    def test_a_calendar_that_never_opens_is_a_BROKEN_UNKNOWN_not_quiet(self):
        """If the calendar says closed for the whole search window, it cannot
        supply the next-open evidence, so the day is UNKNOWN. A broken calendar
        must not manufacture an endless weekend — and it IS a broken calendar,
        so the reading says so structurally."""
        r = VenueSessionProvider(is_trading_day=lambda d: False).read("equities", TUE)
        assert r.state is Expectation.UNKNOWN
        assert r.broken is True

    def test_answered_readings_are_not_broken(self):
        assert VenueSessionProvider().read("equities", SAT).broken is False
        assert VenueSessionProvider().read("equities", TUE).broken is False
        assert VenueSessionProvider().read("nhl", SAT).broken is False
        assert VenueSessionProvider().read("bonds", TUE).broken is False, "unmapped is declared"


class TestReadingShape:
    def test_clock_name(self):
        assert VenueSessionProvider().read("equities", TUE).clock == "venue_session"

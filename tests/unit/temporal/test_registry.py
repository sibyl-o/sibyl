"""`expectation(domain, day)` — the one entry point a consumer calls.

The registry knows which clocks apply to which domain, asks each provider, and
composes. Two properties matter more than the mapping itself:

* It NEVER raises. The first consumer is the trading loop's empty-cycle
  warning path. A provider that throws becomes an UNKNOWN reading that names
  the exception; the cycle continues. A monitoring annotation that can kill a
  book is worse than no annotation.
* A REQUIRED clock with no provider is an UNKNOWN reading, not a skipped one.
  Skipping would let two ACTIVE clocks make a day ACTIVE while the third was
  never measured — the fail-noisy rule violated quietly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from sibyl.temporal import Expectation, Reading
from sibyl.temporal.registry import DOMAIN_CLOCKS, expectation

DAY = date(2026, 9, 7)


@dataclass
class _Fake:
    clock: str
    state: Expectation = Expectation.ACTIVE
    until: date | None = None
    calls: list[tuple[str, date]] = field(default_factory=list)
    raise_with: Exception | None = None

    def read(self, domain: str, as_of: date) -> Reading:
        self.calls.append((domain, as_of))
        if self.raise_with is not None:
            raise self.raise_with
        return Reading(
            clock=self.clock,
            state=self.state,
            reason=f"fake {self.clock}",
            coverage_until=self.until,
        )


class TestClockSelection:
    def test_nhl_reads_venue_and_coverage(self):
        assert DOMAIN_CLOCKS["nhl"] == ("venue_session", "event_coverage")

    def test_weather_reads_all_three(self):
        assert DOMAIN_CLOCKS["weather"] == ("venue_session", "event_coverage", "print_schedule")

    def test_every_paper_domain_is_mapped(self):
        """The seven paper books the watchdog expects. A domain missing here
        can never be anything but UNKNOWN."""
        for dom in ("mlb", "nhl", "nfl", "crypto", "economics", "equities", "weather"):
            assert dom in DOMAIN_CLOCKS, dom

    def test_every_domain_that_reads_event_coverage_is_in_exactly_one_set(self):
        """Structural invariant. A domain whose clocks include event_coverage
        must be in EXACTLY ONE of SCHEDULED (a fetcher exists), ALWAYS_COVERED
        (no schedule to be absent from), or NO_SOURCE_YET (declared UNKNOWN,
        with a reason). In none: an ACCIDENTAL UNKNOWN nothing built on fakes
        will notice — what happened to equities before the synthetic fixtures
        ran. In two: the provider would answer two ways. The difference between
        the first version of this test and this one is that "no source" is now
        a declared state that says why, not a hole."""
        from sibyl.temporal.event_coverage import ALWAYS_COVERED, NO_SOURCE_YET, SCHEDULED

        sets = {
            "SCHEDULED": SCHEDULED,
            "ALWAYS_COVERED": ALWAYS_COVERED,
            "NO_SOURCE_YET": set(NO_SOURCE_YET),
        }
        problems = []
        for d, clocks in DOMAIN_CLOCKS.items():
            if "event_coverage" not in clocks:
                continue
            hits = [name for name, s in sets.items() if d in s]
            if len(hits) != 1:
                problems.append(f"{d}: in {hits or 'NONE'}")
        assert problems == [], f"event_coverage domains must be in exactly one set: {problems}"

    def test_a_provider_for_an_unrequired_clock_is_not_called(self):
        venue, cov, prt = _Fake("venue_session"), _Fake("event_coverage"), _Fake("print_schedule")
        expectation("nhl", DAY, providers=[venue, cov, prt])
        assert prt.calls == [], "nhl does not read print_schedule"
        assert venue.calls == [("nhl", DAY)] and cov.calls == [("nhl", DAY)]

    def test_readings_come_back_in_clock_order_not_provider_order(self):
        cov, venue = _Fake("event_coverage"), _Fake("venue_session")
        v = expectation("nhl", DAY, providers=[cov, venue])
        assert [r.clock for r in v.readings] == ["venue_session", "event_coverage"]


class TestNeverRaises:
    def test_a_throwing_provider_becomes_an_UNKNOWN_reading(self):
        venue = _Fake("venue_session")
        cov = _Fake("event_coverage", raise_with=ConnectionError("pg refused"))
        v = expectation("nhl", DAY, providers=[venue, cov])
        assert v.state is Expectation.UNKNOWN
        bad = [r for r in v.readings if r.clock == "event_coverage"]
        assert len(bad) == 1 and bad[0].state is Expectation.UNKNOWN
        assert "ConnectionError" in bad[0].reason
        # the healthy clock's reading is still there, so the report stays loud
        assert any(r.clock == "venue_session" and r.state is Expectation.ACTIVE for r in v.readings)

    def test_a_provider_returning_the_wrong_clock_is_UNKNOWN(self):
        """A provider that mislabels its reading is a bug in the provider. It
        must surface as an UNKNOWN for the slot it was asked to fill, not be
        trusted under the wrong name."""

        class _Mislabelled:
            clock = "event_coverage"

            def read(self, domain: str, as_of: date) -> Reading:
                return Reading(clock="venue_session", state=Expectation.ACTIVE, reason="oops")

        v = expectation("nhl", DAY, providers=[_Fake("venue_session"), _Mislabelled()])
        assert v.state is Expectation.UNKNOWN


class TestMissingProviderIsNotSkipped:
    def test_a_required_clock_with_no_provider_is_UNKNOWN(self):
        """Two ACTIVE clocks and a third nobody measured is not ACTIVE."""
        v = expectation("weather", DAY, providers=[_Fake("venue_session"), _Fake("event_coverage")])
        assert v.state is Expectation.UNKNOWN
        missing = [r for r in v.readings if r.clock == "print_schedule"]
        assert len(missing) == 1 and "no provider" in missing[0].reason.lower()

    def test_an_unmapped_domain_is_UNKNOWN(self):
        v = expectation("bonds", DAY, providers=[_Fake("venue_session")])
        assert v.state is Expectation.UNKNOWN


class TestComposition:
    def test_nhl_off_season_end_to_end(self):
        venue = _Fake("venue_session")
        cov = _Fake("event_coverage", state=Expectation.QUIET, until=date(2027, 4, 11))
        v = expectation("nhl", DAY, providers=[venue, cov])
        assert v.state is Expectation.QUIET

    def test_all_active_is_active(self):
        v = expectation("crypto", DAY, providers=[_Fake("venue_session"), _Fake("event_coverage")])
        assert v.state is Expectation.ACTIVE

"""The temporal-expectation core: should this domain have produced work today?

Every "quiet" signal in Sibyl is ambiguous. `sibyl-paper-nhl` is active and
enabled with zero ledger rows ever — which reads as process-up/function-dead
until you notice the ledger's entire span is NHL off-season. With the instruments
that existed before this package, "correctly idle" and "running but dead" were
the same observation. Crypto ran function-dead for six weeks that way.

This module pins the COMPOSE rules. Three clocks are read separately because
they fail differently — `venue_session` (is the market open), `event_coverage`
(are there scheduled events), `print_schedule` (when does the data arrive) — and
the NHL case needs all three: venue open, coverage empty, no print due.

The rules encode two decisions taken in panel review and NOT up for revision here:

* UNKNOWN never collapses. One clock that cannot answer makes the verdict
  UNKNOWN, loudly. A provider that guesses is the failure this exists to catch.
* QUIET requires POSITIVE, UNEXPIRED coverage. A provider must show WHY it
  expects nothing. Absence of data is not evidence of quiet — a broken provider
  would otherwise manufacture exactly the silence being detected.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from sibyl.temporal import Expectation, Reading, compose

DAY = date(2026, 9, 7)  # a Monday, Labor Day; NHL off-season, NFL Week 1 week


def _active(clock: str, reason: str = "open") -> Reading:
    return Reading(clock=clock, state=Expectation.ACTIVE, reason=reason)


def _quiet(clock: str, *, until: date | None, reason: str = "nothing scheduled") -> Reading:
    return Reading(clock=clock, state=Expectation.QUIET, reason=reason, coverage_until=until)


def _unknown(clock: str, reason: str = "cannot answer") -> Reading:
    return Reading(clock=clock, state=Expectation.UNKNOWN, reason=reason)


class TestTheNamedIncident:
    def test_nhl_off_season_is_QUIET_not_dead(self):
        """Venue open (Kalshi trades every day), coverage empty with the next
        season already ingested, no print due. The book is correctly idle."""
        v = compose(
            [
                _active("venue_session", "kalshi open"),
                _quiet(
                    "event_coverage", until=date(2027, 4, 11), reason="no games until 2026-10-01"
                ),
            ],
            as_of=DAY,
            domain="nhl",
        )
        assert v.state is Expectation.QUIET

    def test_the_same_readings_with_NO_coverage_evidence_are_UNKNOWN(self):
        """Identical clocks, but the coverage provider cannot show WHY it expects
        nothing. That is the six-week-crypto shape: a dead provider says
        "nothing scheduled" forever. It must not be allowed to say QUIET."""
        v = compose(
            [
                _active("venue_session", "kalshi open"),
                _quiet("event_coverage", until=None, reason="no rows found"),
            ],
            as_of=DAY,
            domain="nhl",
        )
        assert v.state is Expectation.UNKNOWN, (
            "QUIET without positive coverage is absence of data, and absence of "
            "data is exactly what a broken provider produces"
        )


class TestUnknownNeverCollapses:
    def test_one_unknown_clock_makes_the_verdict_unknown(self):
        v = compose(
            [_active("venue_session"), _unknown("event_coverage", "schedule table empty")],
            as_of=DAY,
            domain="nhl",
        )
        assert v.state is Expectation.UNKNOWN

    def test_unknown_beats_a_valid_quiet(self):
        """Fail-noisy ordering: UNKNOWN > QUIET > ACTIVE. Two clocks disagree
        about whether the question is even answerable; the verdict must say so
        rather than pick the calmer answer."""
        v = compose(
            [
                _quiet("venue_session", until=DAY + timedelta(days=30)),
                _unknown("event_coverage"),
            ],
            as_of=DAY,
            domain="mlb",
        )
        assert v.state is Expectation.UNKNOWN

    def test_no_readings_at_all_is_unknown(self):
        """A domain with no registered providers is not ACTIVE by default and
        not QUIET by default. It is a gap in the instrument."""
        v = compose([], as_of=DAY, domain="futures")
        assert v.state is Expectation.UNKNOWN

    def test_an_empty_domain_name_is_unknown(self):
        """`TraderConfig.domain` defaults to "". A trader that does not know its
        own domain cannot be told what to expect; guessing a domain from
        anything else is how this class of defect starts."""
        v = compose([_active("venue_session")], as_of=DAY, domain="")
        assert v.state is Expectation.UNKNOWN
        assert "domain" in v.reason.lower()


class TestQuietRequiresUnexpiredCoverage:
    def test_quiet_with_coverage_ending_today_is_still_quiet(self):
        v = compose([_quiet("event_coverage", until=DAY)], as_of=DAY, domain="nhl")
        assert v.state is Expectation.QUIET

    def test_quiet_with_EXPIRED_coverage_is_unknown(self):
        """The forward window has run out. The provider once knew the schedule
        and no longer does — every July for NHL, when next season is not yet
        published. The honest answer is "cannot tell", not "quiet"."""
        v = compose(
            [_quiet("event_coverage", until=DAY - timedelta(days=1))],
            as_of=DAY,
            domain="nhl",
        )
        assert v.state is Expectation.UNKNOWN
        assert "expired" in v.reason.lower() or "exhausted" in v.reason.lower()

    def test_active_needs_no_coverage_evidence(self):
        """The asymmetry is deliberate: ACTIVE is a positive claim a provider
        made; only QUIET is the claim absence could fake."""
        v = compose([_active("event_coverage", "game tonight")], as_of=DAY, domain="nhl")
        assert v.state is Expectation.ACTIVE


class TestActiveIsAllClocks:
    def test_all_active_is_active(self):
        v = compose(
            [_active("venue_session"), _active("event_coverage"), _active("print_schedule")],
            as_of=DAY,
            domain="weather",
        )
        assert v.state is Expectation.ACTIVE

    def test_venue_closed_with_events_covered_is_quiet(self):
        """Equities on a Saturday: earnings are scheduled all week, but NYSE is
        shut. No work was expected today."""
        v = compose(
            [
                _quiet("venue_session", until=DAY + timedelta(days=1), reason="weekend"),
                _active("event_coverage", "earnings season"),
            ],
            as_of=date(2026, 9, 5),
            domain="equities",
        )
        assert v.state is Expectation.QUIET


class TestTheVerdictIsLoud:
    def test_every_reading_reason_survives_into_the_verdict(self):
        """Fail-noisy means loud in the REPORT. An operator reading a verdict
        must see what each clock said, not a one-word summary."""
        v = compose(
            [
                _active("venue_session", "kalshi open 24/7"),
                _quiet(
                    "event_coverage",
                    until=DAY + timedelta(days=200),
                    reason="season starts 2026-10-01",
                ),
            ],
            as_of=DAY,
            domain="nhl",
        )
        assert "kalshi open 24/7" in v.reason
        assert "season starts 2026-10-01" in v.reason
        assert v.readings == (
            _active("venue_session", "kalshi open 24/7"),
            _quiet(
                "event_coverage", until=DAY + timedelta(days=200), reason="season starts 2026-10-01"
            ),
        )

    def test_verdict_records_domain_and_day(self):
        v = compose([_active("venue_session")], as_of=DAY, domain="crypto")
        assert (v.domain, v.as_of) == ("crypto", DAY)


class TestReadingIsHonestByConstruction:
    def test_a_reading_must_carry_a_reason(self):
        with pytest.raises(ValueError):
            Reading(clock="venue_session", state=Expectation.ACTIVE, reason="")

    def test_a_reading_must_name_a_known_clock(self):
        """Three clocks. A fourth is a design change, not a typo to tolerate."""
        with pytest.raises(ValueError):
            Reading(clock="vibes", state=Expectation.ACTIVE, reason="x")

    @pytest.mark.parametrize("bad", [None, "active", 1, "unknown"])
    def test_a_reading_must_carry_a_real_expectation(self, bad):
        """Kimi (round 1): `state=None` passed construction and fell through
        `compose()`'s ordering — neither UNKNOWN nor QUIET — into ACTIVE.
        Absence coerced to fine, inside the module that exists to end that."""
        with pytest.raises(ValueError, match="Expectation"):
            Reading(clock="venue_session", state=bad, reason="x")

    def test_a_broken_reading_must_be_unknown(self):
        """An instrument that failed cannot also have answered."""
        with pytest.raises(ValueError, match="broken"):
            Reading(clock="venue_session", state=Expectation.ACTIVE, reason="x", broken=True)
        with pytest.raises(ValueError, match="broken"):
            Reading(
                clock="venue_session",
                state=Expectation.QUIET,
                reason="x",
                coverage_until=DAY,
                broken=True,
            )
        r = Reading(clock="venue_session", state=Expectation.UNKNOWN, reason="x", broken=True)
        assert r.broken is True


class TestBrokenIsStructural:
    """Rule 3. The harness gates on `Verdict.broken`, never on the reason's
    prose — round 1 found `"NYSE calendar raised …"` evading a substring
    contract. So the flag has to be carried by the fold, exactly."""

    def test_a_broken_reading_makes_the_verdict_broken(self):
        v = compose(
            [
                _active("venue_session"),
                Reading(
                    clock="event_coverage",
                    state=Expectation.UNKNOWN,
                    reason="schedule source unavailable: OperationalError: down",
                    broken=True,
                ),
            ],
            as_of=DAY,
            domain="nhl",
        )
        assert v.state is Expectation.UNKNOWN
        assert v.broken is True

    def test_a_declared_unknown_is_not_broken(self):
        v = compose(
            [_active("venue_session"), _unknown("event_coverage", "no source yet")],
            as_of=DAY,
            domain="equities",
        )
        assert v.state is Expectation.UNKNOWN
        assert v.broken is False

    def test_quiet_without_evidence_is_a_BROKEN_unknown(self):
        """A provider that says QUIET and cannot show why is the dead-provider
        shape rule 2 catches — an instrument defect, so the harness must see it."""
        v = compose(
            [_active("venue_session"), _quiet("event_coverage", until=None, reason="no rows")],
            as_of=DAY,
            domain="nhl",
        )
        assert v.state is Expectation.UNKNOWN
        assert v.broken is True

    def test_quiet_with_expired_coverage_is_a_declared_unknown(self):
        """The forward window ran out: the provider once knew and no longer
        does. A true state, the same one event_coverage reports as exhausted."""
        v = compose(
            [_quiet("event_coverage", until=DAY - timedelta(days=1))], as_of=DAY, domain="nhl"
        )
        assert v.state is Expectation.UNKNOWN
        assert v.broken is False

    def test_healthy_readings_compose_unbroken(self):
        for readings in (
            [_active("venue_session"), _active("event_coverage")],
            [_active("venue_session"), _quiet("event_coverage", until=DAY + timedelta(days=30))],
        ):
            assert compose(readings, as_of=DAY, domain="nhl").broken is False

    def test_verdict_is_frozen(self):
        v = compose([_active("venue_session")], as_of=DAY, domain="crypto")
        with pytest.raises((AttributeError, TypeError)):
            v.state = Expectation.QUIET  # type: ignore[misc]

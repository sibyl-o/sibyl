"""Cover for ``station_tz.latest_closed_local_day`` — the READ-side anchor.

``local_day_has_closed`` answers "may I settle this day yet?"; this answers
"which is the newest day I may read?". They are one rule and this file's job is
to keep them one rule, because the whole point of adding the second function was
to stop the trainers deriving their own answer from ``datetime.now(UTC).date()``.

The binding identity, pinned below across zones, DST transitions and the margin:

    local_day_has_closed(city, d, now=n) is (d <= latest_closed_local_day(city, now=n))

A convention change on either side breaks it — ``>=`` to ``>``, the margin's
sign, the day the answer lands on.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from sibyl.domains.weather.station_tz import (
    CITY_TIMEZONES,
    LOCAL_DAY_CLOSE_MARGIN_MINUTES,
    latest_closed_local_day,
    local_day_has_closed,
)

# One city per distinct offset behaviour in CITY_TIMEZONES, plus Phoenix, which
# never shifts, and Detroit, which keeps Eastern rules in its own zone.
_REPRESENTATIVE = ["NYC", "CHI", "DEN", "LAX", "PHX", "DTW"]


def _instants(start: datetime, *, hours: int) -> list[datetime]:
    return [start + timedelta(hours=h) for h in range(hours)]


class TestAgreesWithLocalDayHasClosed:
    """The two functions are one rule. This is the anti-drift mechanism."""

    @pytest.mark.parametrize("city", _REPRESENTATIVE)
    def test_identity_holds_hour_by_hour_over_a_week(self, city: str) -> None:
        for now in _instants(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), hours=24 * 7):
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            # Sweep days either side of the anchor: the identity must hold for
            # days that have closed, the boundary day, and days that have not.
            for offset in range(-3, 4):
                day = anchor + timedelta(days=offset)
                assert local_day_has_closed(city, day, now=now) is (day <= anchor), (
                    f"{city} now={now.isoformat()} day={day} anchor={anchor}"
                )

    @pytest.mark.parametrize("city", _REPRESENTATIVE)
    def test_identity_holds_across_the_autumn_dst_transition(self, city: str) -> None:
        # US DST ends 2026-11-01. Phoenix does not move; the rest gain an hour.
        for now in _instants(datetime(2026, 10, 31, 0, 0, tzinfo=UTC), hours=24 * 3):
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            for offset in range(-2, 3):
                day = anchor + timedelta(days=offset)
                assert local_day_has_closed(city, day, now=now) is (day <= anchor)

    @pytest.mark.parametrize("city", _REPRESENTATIVE)
    def test_identity_holds_across_the_spring_dst_transition(self, city: str) -> None:
        # US DST begins 2026-03-08.
        for now in _instants(datetime(2026, 3, 7, 0, 0, tzinfo=UTC), hours=24 * 3):
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            for offset in range(-2, 3):
                day = anchor + timedelta(days=offset)
                assert local_day_has_closed(city, day, now=now) is (day <= anchor)

    @pytest.mark.parametrize("city", _REPRESENTATIVE)
    @pytest.mark.parametrize("start", [datetime(2026, 3, 8, 0, 0), datetime(2026, 11, 1, 0, 0)])
    def test_identity_holds_hour_by_hour_through_both_transition_days(
        self, city: str, start: datetime
    ) -> None:
        """Every hour of both DST days, at the margin the system actually uses."""
        for h in range(24):
            now = start.replace(tzinfo=UTC) + timedelta(hours=h)
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            for offset in range(-3, 4):
                day = anchor + timedelta(days=offset)
                assert local_day_has_closed(city, day, now=now) is (day <= anchor), (
                    f"{city} now={now.isoformat()} day={day} anchor={anchor}"
                )

    @pytest.mark.parametrize("margin", [0, 30, LOCAL_DAY_CLOSE_MARGIN_MINUTES, 180, 1500])
    def test_identity_holds_for_any_margin_including_one_over_a_day(self, margin: int) -> None:
        # 1500 minutes is more than a day. A walk-back loop with a fixed bound
        # would return the wrong day here; the closed form does not.
        for now in _instants(datetime(2026, 9, 12, 0, 0, tzinfo=UTC), hours=30):
            anchor = latest_closed_local_day("LAX", now=now, margin_minutes=margin)
            assert anchor is not None
            for offset in range(-3, 4):
                day = anchor + timedelta(days=offset)
                assert local_day_has_closed("LAX", day, now=now, margin_minutes=margin) is (
                    day <= anchor
                )


class TestTheIdentityHasALimitAndItIsNotMine:
    """A margin that SPANS a DST transition breaks the identity. Pinned, not hidden.

    Found by running a panel leg's suggested mutation (a wall-clock/instant swap)
    and discovering the unmutated code already fails a margin sweep across a
    transition day. The divergence is real, and it is on the OTHER side:

    * ``local_day_has_closed`` computes ``closes_at + timedelta(margin)`` where
      ``closes_at`` is an AWARE LOCAL datetime. Python adds a timedelta to an
      aware datetime in WALL-CLOCK terms, so the result keeps the same nominal
      offset rules and a span crossing a transition gains or loses an hour.
    * ``latest_closed_local_day`` subtracts the margin from the INSTANT, before
      any zone conversion, which is elapsed time.

    Worked example below: NYC, 2026-11-01T09:00Z, margin 300. Midnight Nov 1 is
    04:00Z (EDT); wall-clock +5h lands 10:00Z, elapsed +5h lands 09:00Z, and the
    two functions disagree about whether Oct 31 has closed.

    THIS CANNOT BITE AT THE SHIPPED MARGIN. US transitions happen at 02:00 local;
    ``LOCAL_DAY_CLOSE_MARGIN_MINUTES`` is 60, so midnight-plus-margin is 01:00
    local and the span never reaches the transition. Both DST identity tests
    above pass at the default margin for every representative city and every hour
    of both transition days.

    It is pinned here rather than fixed because ``local_day_has_closed`` is the
    merged settlement gate (PR #2134) and changing its arithmetic changes when
    contracts settle. That is an ADR-029 follow-up, not a quarantine PR's to make.
    """

    def test_the_two_disagree_when_the_margin_spans_a_transition(self) -> None:
        now = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
        anchor = latest_closed_local_day("NYC", now=now, margin_minutes=300)
        assert anchor == date(2026, 10, 31)
        # The identity would require True here. It is False, by an hour.
        assert local_day_has_closed("NYC", date(2026, 10, 31), now=now, margin_minutes=300) is False
        # One hour later they agree again, which is the size of the discrepancy.
        later = now + timedelta(hours=1)
        assert (
            local_day_has_closed("NYC", date(2026, 10, 31), now=later, margin_minutes=300) is True
        )

    def test_no_such_gap_exists_at_the_shipped_margin(self) -> None:
        """The span that matters, over both transitions, every zone, every hour."""
        for start in (datetime(2026, 3, 8, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)):
            for city in _REPRESENTATIVE:
                for h in range(24):
                    now = start + timedelta(hours=h)
                    anchor = latest_closed_local_day(city, now=now)
                    assert anchor is not None
                    assert local_day_has_closed(city, anchor, now=now) is True
                    assert local_day_has_closed(city, anchor + timedelta(days=1), now=now) is False


class TestTheDefectItself:
    """The specific hours that made the settlement gate wrong."""

    def test_at_0030z_a_pacific_station_is_two_days_behind_the_utc_day(self) -> None:
        # 2026-09-12T00:30Z is 2026-09-11 17:30 PDT. The newest CLOSED local day
        # at LAX is 2026-09-10. `datetime.now(UTC).date()` says 2026-09-12 — the
        # gate's whole 7-hour error, and the reason a UTC anchor is not one day.
        now = datetime(2026, 9, 12, 0, 30, tzinfo=UTC)
        assert latest_closed_local_day("LAX", now=now) == date(2026, 9, 10)
        assert now.date() == date(2026, 9, 12)

    def test_the_margin_holds_the_anchor_back_through_local_midnight(self) -> None:
        # 2026-09-12T04:30Z is 2026-09-12 00:30 EDT — the local day 09-11 ended
        # 30 minutes ago, inside the 60-minute margin that exists because the
        # last routine METAR of a day is stamped :53 and published after it.
        now = datetime(2026, 9, 12, 4, 30, tzinfo=UTC)
        assert latest_closed_local_day("NYC", now=now) == date(2026, 9, 10)
        # ...and one minute past the margin it advances.
        assert latest_closed_local_day("NYC", now=now + timedelta(minutes=31)) == date(2026, 9, 11)

    def test_phoenix_does_not_shift_with_dst(self) -> None:
        # Same wall-clock instant relative to local midnight, either side of the
        # US transition: Phoenix's answer moves by exactly one day, not by an
        # hour's worth of boundary slip.
        summer = latest_closed_local_day("PHX", now=datetime(2026, 7, 15, 12, 0, tzinfo=UTC))
        winter = latest_closed_local_day("PHX", now=datetime(2026, 12, 15, 12, 0, tzinfo=UTC))
        assert summer == date(2026, 7, 14)
        assert winter == date(2026, 12, 14)


class TestFailsClosed:
    def test_unknown_city_returns_none_not_a_utc_guess(self) -> None:
        assert latest_closed_local_day("NOPE", now=datetime(2026, 9, 12, tzinfo=UTC)) is None

    def test_empty_city_returns_none(self) -> None:
        assert latest_closed_local_day("", now=datetime(2026, 9, 12, tzinfo=UTC)) is None

    def test_naive_now_raises_rather_than_guessing_a_zone(self) -> None:
        with pytest.raises(ValueError, match="tz-aware"):
            latest_closed_local_day("NYC", now=datetime(2026, 9, 12, 0, 0))  # noqa: DTZ001

    def test_every_mapped_city_resolves(self) -> None:
        now = datetime(2026, 9, 12, 18, 0, tzinfo=UTC)
        for city in CITY_TIMEZONES:
            assert latest_closed_local_day(city, now=now) is not None, city


class TestReaderWindowsNeverMoveNewer:
    """The property ``OBSERVATION_PUBLICATION_LAG_DAYS = 2`` was chosen for.

    Splitting one magic offset into "the day must have closed" plus "the
    observations must have been published" must not let either trainer reach a
    day it would not have reached before. A day whose observations are still
    arriving reads as a LOWER high and a SMALLER precipitation sum — the
    silencing direction #2106 was filed about — so the freshest fetched day is
    allowed to move OLDER and never newer.
    """

    @pytest.mark.parametrize("city", _REPRESENTATIVE)
    @pytest.mark.parametrize("old_offset", [3, 2])  # trainer used 3, bias_trainer 2
    def test_freshest_day_is_never_newer_than_the_old_utc_anchor(
        self, city: str, old_offset: int
    ) -> None:
        from sibyl.domains.weather.data.nws_fetcher import OBSERVATION_PUBLICATION_LAG_DAYS

        for now in _instants(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), hours=24 * 7):
            old_freshest = now.date() - timedelta(days=old_offset)
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            new_freshest = anchor - timedelta(days=OBSERVATION_PUBLICATION_LAG_DAYS)
            assert new_freshest <= old_freshest, (
                f"{city} now={now.isoformat()} new={new_freshest} old={old_freshest}"
            )

    def test_the_lag_is_pinned_in_both_directions(self) -> None:
        """ "Never newer" is one-sided and cannot see the constant growing.

        ``2 -> 3`` preserves ``new_freshest <= old_freshest`` trivially, so the
        property test above stays green while every training window silently
        goes a day staler (hand mutation R3, SURVIVED). Only ``2 -> 1`` violates
        the floor. Pin the value itself; changing it is a deliberate act that
        should have to edit this line and the reasoning in ``nws_fetcher``.
        """
        from sibyl.domains.weather.data.nws_fetcher import OBSERVATION_PUBLICATION_LAG_DAYS

        assert OBSERVATION_PUBLICATION_LAG_DAYS == 2

    @pytest.mark.parametrize("city", _REPRESENTATIVE)
    def test_the_freshest_day_has_always_closed(self, city: str) -> None:
        """The structural half of the guarantee, stated separately from the lag."""
        from sibyl.domains.weather.data.nws_fetcher import OBSERVATION_PUBLICATION_LAG_DAYS

        for now in _instants(datetime(2026, 9, 10, 0, 0, tzinfo=UTC), hours=24 * 7):
            anchor = latest_closed_local_day(city, now=now)
            assert anchor is not None
            freshest = anchor - timedelta(days=OBSERVATION_PUBLICATION_LAG_DAYS)
            assert local_day_has_closed(city, freshest, now=now) is True

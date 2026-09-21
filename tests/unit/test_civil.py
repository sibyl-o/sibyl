"""The civil-day contract, including the cases a fixed offset gets wrong.

Every defect in this week's time-basis sweep was a basis mismatch rather than a
precision failure, so these tests are about *which calendar*, not about
microseconds. The ones that matter most are the ones a plausible-looking
implementation passes anyway: a fixed ``+4h`` "ET" offset is right in EDT and an
hour wrong in EST, and a rule that treats a session day as a civil day is right
for 17 hours a day and wrong for the other 7.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sibyl.civil import (
    Basis,
    DayCount,
    business_days_between,
    civil_day,
    civil_day_index,
    day_bounds,
    day_has_closed,
    minus_business_days,
    today,
)

UTC = dt.UTC


class TestEveryDeclaredBasisExists:
    """The names are the contract, so their existence is the first thing to pin.

    An earlier head of this file declared five bases and produced three:
    `_Rule` had value equality, `ZoneInfo` caches instances, so `Enum` ALIASED
    `NYSE_SESSION` onto `KALSHI_ET` and `INTERNAL_UTC` onto `VENUE_UTC`. The fix
    was `eq=False` on `_Rule`.

    Panel round 2, six of six legs: that fix shipped with no regression test.
    `NYSE_SESSION` and `INTERNAL_UTC` were not referenced anywhere in `tests/`,
    nothing asserted the member count, and reverting `eq=False` left all 24
    tests in this file green while two of the five names stopped existing. In a
    module whose entire purpose is NAMING the calendar, that is the mutation
    that matters most.
    """

    EXPECTED = {"KALSHI_ET", "NYSE_SESSION", "CME_TRADE_DATE", "VENUE_UTC", "INTERNAL_UTC"}

    def test_the_member_count_is_pinned(self):
        assert len(Basis) == 5, (
            f"expected 5 bases, found {len(Basis)}: {[b.name for b in Basis]}. "
            "A member that vanishes here has been ALIASED onto an earlier one, "
            "which is what happens the moment `_Rule` regains value equality."
        )

    def test_every_declared_name_is_its_own_member(self):
        assert {b.name for b in Basis} == self.EXPECTED

    @pytest.mark.parametrize("name", sorted(EXPECTED))
    def test_each_name_reports_itself(self, name):
        """`Basis.NYSE_SESSION.name` returning `"KALSHI_ET"` is the exact
        observable of the aliasing bug."""
        assert Basis[name].name == name

    def test_the_two_eastern_bases_are_distinct_members(self):
        """`KALSHI_ET` and `NYSE_SESSION` carry the same zone and the same day
        start. Only identity semantics keep them apart."""
        assert Basis.NYSE_SESSION is not Basis.KALSHI_ET

    def test_the_two_utc_bases_are_distinct_members(self):
        assert Basis.INTERNAL_UTC is not Basis.VENUE_UTC

    def test_the_unexercised_bases_actually_derive_a_day(self):
        """Both members the old suite never called. A basis that exists only as
        a name is decorative; these assert it answers."""
        instant = dt.datetime(2026, 9, 15, 0, 20, tzinfo=UTC)
        assert civil_day(instant, Basis.NYSE_SESSION) == dt.date(2026, 9, 14)
        assert civil_day(instant, Basis.INTERNAL_UTC) == dt.date(2026, 9, 15)

    def test_day_bounds_answers_for_them_too(self):
        start, end = day_bounds(dt.date(2026, 1, 15), Basis.NYSE_SESSION)
        assert start == dt.datetime(2026, 1, 15, 5, 0, tzinfo=UTC)
        start, end = day_bounds(dt.date(2026, 1, 15), Basis.INTERNAL_UTC)
        assert (start, end) == (
            dt.datetime(2026, 1, 15, 0, 0, tzinfo=UTC),
            dt.datetime(2026, 1, 16, 0, 0, tzinfo=UTC),
        )


class TestANaiveInstantIsRefused:
    def test_civil_day_raises_rather_than_guessing(self):
        with pytest.raises(ValueError, match="naive"):
            civil_day(dt.datetime(2026, 9, 20, 12, 0), Basis.KALSHI_ET)

    def test_the_message_says_why(self):
        with pytest.raises(ValueError) as e:
            civil_day(dt.datetime(2026, 9, 20), Basis.VENUE_UTC)
        assert "unknowable" in str(e.value)


class TestTheDayDependsOnTheBasis:
    def test_one_instant_is_two_different_days(self):
        """20:20 ET on the 14th is 00:20 UTC on the 15th. This single instant is
        the whole defect class: both answers are correct, and code that does not
        say which one it wants gets whichever the host happens to supply."""
        instant = dt.datetime(2026, 9, 15, 0, 20, tzinfo=UTC)
        assert civil_day(instant, Basis.KALSHI_ET) == dt.date(2026, 9, 14)
        assert civil_day(instant, Basis.VENUE_UTC) == dt.date(2026, 9, 15)

    def test_an_afternoon_instant_agrees_across_bases(self):
        instant = dt.datetime(2026, 9, 20, 17, 0, tzinfo=UTC)
        assert (
            civil_day(instant, Basis.KALSHI_ET)
            == civil_day(instant, Basis.VENUE_UTC)
            == dt.date(2026, 9, 20)
        )

    def test_today_takes_an_injected_clock(self):
        assert today(Basis.KALSHI_ET, now=dt.datetime(2026, 9, 15, 3, 0, tzinfo=UTC)) == dt.date(
            2026, 9, 14
        )


class TestATimezoneIsNotATradingCalendar:
    """The correction a "just name the zone" design gets wrong.

    CME trade dates roll at 17:00 CT on the previous calendar day. A Sunday-evening
    instant is civil Sunday in Chicago and belongs to Monday's trade date, and both
    values carry the same zone — so a type carrying only a ZoneInfo could not tell
    them apart.
    """

    def test_a_sunday_evening_instant_is_mondays_trade_date(self):
        # 2026-09-13 is a Sunday. 22:30 UTC = 17:30 CDT, past the 17:00 roll.
        instant = dt.datetime(2026, 9, 13, 22, 30, tzinfo=UTC)
        assert civil_day(instant, Basis.CME_TRADE_DATE) == dt.date(2026, 9, 14)

    def test_the_same_instant_is_still_sunday_on_a_plain_chicago_calendar(self):
        instant = dt.datetime(2026, 9, 13, 22, 30, tzinfo=UTC)
        chicago_civil = instant.astimezone(Basis.CME_TRADE_DATE.zone).date()
        assert chicago_civil == dt.date(2026, 9, 13)
        assert civil_day(instant, Basis.CME_TRADE_DATE) != chicago_civil, (
            "the trade date and the civil day must be able to disagree, or the "
            "basis is only a timezone wearing a different name"
        )

    def test_before_the_roll_the_trade_date_is_the_same_day(self):
        # 20:00 UTC = 15:00 CDT, before the 17:00 roll.
        instant = dt.datetime(2026, 9, 14, 20, 0, tzinfo=UTC)
        assert civil_day(instant, Basis.CME_TRADE_DATE) == dt.date(2026, 9, 14)


class TestDayBoundsIsDstCorrect:
    """What replaces the two hardcoded ``_NY_MIDNIGHT_UTC_HOUR = 4`` constants,
    which are right in EDT and an hour wrong in EST."""

    def test_an_edt_day_starts_at_04_00_utc(self):
        start, end = day_bounds(dt.date(2026, 9, 20), Basis.KALSHI_ET)
        assert start == dt.datetime(2026, 9, 20, 4, 0, tzinfo=UTC)
        assert end == dt.datetime(2026, 9, 21, 4, 0, tzinfo=UTC)

    def test_an_est_day_starts_at_05_00_utc(self):
        """The hardcoded +4 is wrong here, by exactly one hour, for four months a
        year."""
        start, _ = day_bounds(dt.date(2026, 1, 15), Basis.KALSHI_ET)
        assert start == dt.datetime(2026, 1, 15, 5, 0, tzinfo=UTC)

    def test_spring_forward_is_a_23_hour_day(self):
        start, end = day_bounds(dt.date(2026, 3, 8), Basis.KALSHI_ET)
        assert end - start == dt.timedelta(hours=23)

    def test_fall_back_is_a_25_hour_day(self):
        start, end = day_bounds(dt.date(2026, 11, 1), Basis.KALSHI_ET)
        assert end - start == dt.timedelta(hours=25)

    def test_bounds_round_trip_with_civil_day(self):
        for day in (dt.date(2026, 3, 8), dt.date(2026, 11, 1), dt.date(2026, 7, 4)):
            start, end = day_bounds(day, Basis.KALSHI_ET)
            assert civil_day(start, Basis.KALSHI_ET) == day
            assert civil_day(end - dt.timedelta(microseconds=1), Basis.KALSHI_ET) == day
            assert civil_day(end, Basis.KALSHI_ET) == day + dt.timedelta(days=1)


class TestDayHasClosed:
    def test_a_day_is_not_closed_while_it_is_still_running(self):
        # 2026-08-15 00:05 UTC — the 14th is still running in ET.
        now = dt.datetime(2026, 8, 15, 0, 5, tzinfo=UTC)
        assert day_has_closed(dt.date(2026, 8, 14), Basis.KALSHI_ET, now=now) is False

    def test_a_day_is_closed_after_its_end(self):
        now = dt.datetime(2026, 8, 15, 5, 0, tzinfo=UTC)
        assert day_has_closed(dt.date(2026, 8, 14), Basis.KALSHI_ET, now=now) is True

    def test_the_margin_delays_the_answer(self):
        """For a source whose last observation of a day is published after the day
        ends. It errs toward waiting, which is the recoverable direction."""
        just_after = dt.datetime(2026, 8, 15, 4, 10, tzinfo=UTC)
        assert day_has_closed(dt.date(2026, 8, 14), Basis.KALSHI_ET, now=just_after) is True
        assert (
            day_has_closed(
                dt.date(2026, 8, 14),
                Basis.KALSHI_ET,
                now=just_after,
                margin=dt.timedelta(hours=1),
            )
            is False
        )


class TestDayBoundsOnASessionDay:
    """``day_bounds`` on the one basis whose day does not start at local midnight.

    Every other ``day_bounds`` / ``day_has_closed`` test uses ``KALSHI_ET``, whose
    offset is zero — so the line that applies the offset to the END bound could
    be deleted outright and the suite would stay green (panel review, round 2).
    Under that deletion a CME trade date would run from 17:00 CT to the NEXT
    local midnight: 31 hours, and ``day_has_closed`` seven hours late.
    """

    def test_a_cme_trade_date_runs_from_17_00_ct_to_17_00_ct(self):
        # Monday 2026-09-07's trade date opens Sunday 17:00 CDT = 22:00Z.
        start, end = day_bounds(dt.date(2026, 9, 7), Basis.CME_TRADE_DATE)
        assert start == dt.datetime(2026, 9, 6, 22, 0, tzinfo=UTC)
        assert end == dt.datetime(2026, 9, 7, 22, 0, tzinfo=UTC)
        assert end - start == dt.timedelta(hours=24)

    def test_the_end_bound_carries_the_offset_too(self):
        """The specific mutation: drop ``end_local += offset`` and the end becomes
        local midnight, 05:00Z on the 8th."""
        _, end = day_bounds(dt.date(2026, 9, 7), Basis.CME_TRADE_DATE)
        assert end != dt.datetime(2026, 9, 8, 5, 0, tzinfo=UTC), (
            "the end bound is local midnight — the session offset was applied to the "
            "start only, so the trade date is 31 hours long"
        )

    def test_a_fall_back_trade_date_is_25_hours(self):
        """2026-11-01 opens Saturday 17:00 CDT (22:00Z) and closes Sunday 17:00 CST
        (23:00Z): the transition sits inside the session."""
        start, end = day_bounds(dt.date(2026, 11, 1), Basis.CME_TRADE_DATE)
        assert start == dt.datetime(2026, 10, 31, 22, 0, tzinfo=UTC)
        assert end == dt.datetime(2026, 11, 1, 23, 0, tzinfo=UTC)
        assert end - start == dt.timedelta(hours=25)

    def test_day_has_closed_answers_at_17_00_ct_not_midnight(self):
        day = dt.date(2026, 9, 7)
        just_before = dt.datetime(2026, 9, 7, 21, 59, 59, tzinfo=UTC)
        at_close = dt.datetime(2026, 9, 7, 22, 0, tzinfo=UTC)
        assert day_has_closed(day, Basis.CME_TRADE_DATE, now=just_before) is False
        assert day_has_closed(day, Basis.CME_TRADE_DATE, now=at_close) is True

    def test_bounds_round_trip_with_civil_day_on_the_session_basis(self):
        for day in (dt.date(2026, 9, 7), dt.date(2026, 11, 1), dt.date(2026, 3, 9)):
            start, end = day_bounds(day, Basis.CME_TRADE_DATE)
            assert civil_day(start, Basis.CME_TRADE_DATE) == day
            assert civil_day(end - dt.timedelta(microseconds=1), Basis.CME_TRADE_DATE) == day
            assert civil_day(end, Basis.CME_TRADE_DATE) == day + dt.timedelta(days=1)


class TestBusinessDaysMustSayWhichCalendar:
    def test_count_is_required(self):
        with pytest.raises(TypeError):
            business_days_between(dt.date(2026, 9, 1), dt.date(2026, 9, 8))  # type: ignore[call-arg]

    def test_minus_business_days_requires_count_too(self):
        with pytest.raises(TypeError):
            minus_business_days(dt.date(2026, 9, 8), 5)  # type: ignore[call-arg]

    def test_a_weekend_is_skipped_by_both_calendars(self):
        fri, mon = dt.date(2026, 9, 4), dt.date(2026, 9, 7)
        for count in DayCount:
            assert business_days_between(fri, mon, count=count) == 1

    def test_the_direction_is_signed(self):
        a, b = dt.date(2026, 9, 8), dt.date(2026, 9, 11)
        assert business_days_between(a, b, count=DayCount.WEEKDAY) == 3
        assert business_days_between(b, a, count=DayCount.WEEKDAY) == -3
        assert business_days_between(a, a, count=DayCount.WEEKDAY) == 0


class TestTheHolidayCalendarMustActuallyHaveHolidays:
    """Panel review, two legs independently: ``DayCount.NYSE`` with a stale or
    empty holiday table is ``DayCount.WEEKDAY`` with a false sense of security,
    and nothing would fail. These are the tests that notice.

    2026-09-07 is Labor Day — the day this module was written, and a day all six
    pre-existing copies of this arithmetic counted as a business day.
    """

    LABOR_DAY = dt.date(2026, 9, 7)

    def test_labor_day_is_not_an_NYSE_business_day(self):
        assert business_days_between(self.LABOR_DAY, dt.date(2026, 9, 8), count=DayCount.NYSE) == 0

    def test_and_the_weekday_calendar_disagrees_which_is_the_point(self):
        """If these two ever agree, the NYSE calendar has gone empty and the enum
        has quietly become decorative."""
        assert (
            business_days_between(self.LABOR_DAY, dt.date(2026, 9, 8), count=DayCount.WEEKDAY) == 1
        )

    def test_the_business_day_before_labor_day_skips_it(self):
        assert minus_business_days(dt.date(2026, 9, 8), 1, count=DayCount.NYSE) == dt.date(
            2026, 9, 4
        )
        assert minus_business_days(dt.date(2026, 9, 8), 1, count=DayCount.WEEKDAY) == self.LABOR_DAY

    def test_the_calendar_covers_the_current_year(self):
        """A hardcoded holiday table expires. `festina/nyse_calendar.py` carries
        2024-2027, so this fails in 2028 with a message that says what to do,
        rather than silently degrading to weekends-only.

        The current year is derived through the contract rather than through
        ``date.today()``. The old spelling was a bare host-local derivation
        inside the test file of the module that exists to ban them, and it sat
        under a ``# noqa`` where the gate could never see it: ``tests/`` is not
        a scan root.
        """
        from sibyl.trading.festina.nyse_calendar import _FULL_HOLIDAYS

        years = {d.year for d in _FULL_HOLIDAYS}
        this_year = today(Basis.NYSE_SESSION).year
        assert this_year in years, (
            f"the NYSE holiday table covers {min(years)}-{max(years)} and does not "
            f"include {this_year}; DayCount.NYSE has silently become DayCount.WEEKDAY"
        )
        assert this_year + 1 in years, "no holidays known for next year either"

    @pytest.mark.parametrize("year", [2019, 2028])
    def test_a_year_outside_the_table_raises_rather_than_answering(self, year):
        """The guard that makes `DayCount.NYSE` fail loudly instead of silently
        becoming `DayCount.WEEKDAY`.

        Panel round 2, four legs independently: this raise is the module's
        anti-silencing control and nothing crossed it. Every existing NYSE test
        sits inside the covered span, so deleting the guard — answering 2019
        with Christmas counted as a trading day — left the suite green.
        """
        with pytest.raises(ValueError, match="no holiday data"):
            business_days_between(dt.date(year, 12, 24), dt.date(year, 12, 28), count=DayCount.NYSE)

    @pytest.mark.parametrize("year", [2019, 2028])
    def test_minus_business_days_refuses_outside_the_table_too(self, year):
        with pytest.raises(ValueError, match="no holiday data"):
            minus_business_days(dt.date(year, 12, 28), 2, count=DayCount.NYSE)

    def test_the_weekday_calendar_still_answers_outside_the_table(self):
        """`WEEKDAY` models no holidays, so it has no table to run out of. The
        refusal must be scoped to `NYSE`, or the guard would break backtests
        that correctly asked for weekends-only."""
        # [24, 28) is Tue-Fri 2019: four weekdays, Christmas Day among them.
        # That is the whole point — WEEKDAY is allowed to count it, NYSE is not
        # allowed to guess.
        assert (
            business_days_between(
                dt.date(2019, 12, 24), dt.date(2019, 12, 28), count=DayCount.WEEKDAY
            )
            == 4
        )


class TestTheVectorFormAgreesWithTheScalarOne:
    """`civil_day_index` is `civil_day` for an index, and must stay that.

    The reason a vector form exists at all is that stripping the zone off an
    index — `tz_localize(None)` — is how two indexes labelling the SAME day
    stopped comparing equal (issue #2108: an NYSE bar at `2024-07-18 04:00:00`
    beside a factor row at `2024-07-18 00:00:00`, intersecting to nothing with
    no error). So the contract is: derive on a NAMED basis, keep the zone on
    the value, and give the same answer the scalar function gives.
    """

    # Spring forward, fall back, both NYSE stamp offsets, the CME Sunday roll,
    # and a UTC year boundary — the instants where a fixed offset goes wrong.
    INSTANTS = [
        "2024-03-10 06:30:00Z",
        "2024-03-10 07:30:00Z",
        "2024-11-03 05:30:00Z",
        "2024-11-03 06:30:00Z",
        "2024-07-18 04:00:00Z",
        "2024-01-16 05:00:00Z",
        "2024-07-14 22:30:00Z",
        "2024-12-31 23:59:59Z",
    ]

    @pytest.mark.parametrize("basis", list(Basis), ids=lambda b: b.name)
    def test_every_entry_matches_civil_day_on_every_basis(self, basis):
        pd = pytest.importorskip("pandas")
        idx = pd.to_datetime(self.INSTANTS, utc=True)
        got = civil_day_index(idx, basis)
        want = [civil_day(ts.to_pydatetime(), basis) for ts in idx]
        assert [label.date() for label in got] == want

    def test_the_result_keeps_its_zone(self):
        """Aware out, not naive. A stripped label is the defect, not the fix."""
        pd = pytest.importorskip("pandas")
        got = civil_day_index(pd.to_datetime(["2024-07-18 04:00:00Z"], utc=True), Basis.KALSHI_ET)
        assert got.tz is not None
        assert str(got.tz) == "America/New_York"

    def test_two_clocks_for_one_session_now_intersect(self):
        """The #2108 pair, reduced to two lines."""
        pd = pytest.importorskip("pandas")
        bar = pd.to_datetime(["2024-07-17 04:00:00Z", "2024-07-18 04:00:00Z"], utc=True)
        factor_day = pd.to_datetime(["2024-07-17", "2024-07-18"])
        assert len(bar.tz_localize(None).intersection(factor_day)) == 0  # the defect
        assert (
            len(
                civil_day_index(bar, Basis.NYSE_SESSION).intersection(
                    civil_day_index(factor_day, Basis.NYSE_SESSION)
                )
            )
            == 2
        )

    def test_a_naive_index_is_localized_rather_than_refused(self):
        """`civil_day` refuses a naive INSTANT; a naive daily INDEX is a contract.

        The French factor file publishes tz-naive days, and so does every
        `bdate_range`. Refusing would reject the data this exists to join.
        """
        pd = pytest.importorskip("pandas")
        days = pd.bdate_range("2024-03-06", periods=8)
        got = civil_day_index(days, Basis.NYSE_SESSION)
        assert [label.date() for label in got] == [d.date() for d in days]

    def test_a_stray_time_of_day_on_a_naive_index_cannot_survive(self):
        """Otherwise the localized value carries a second, invisible basis."""
        pd = pytest.importorskip("pandas")
        messy = pd.to_datetime(["2024-07-18 09:30:00", "2024-07-18 16:00:00"])
        got = civil_day_index(messy, Basis.NYSE_SESSION)
        assert got[0] == got[1]
        assert got[0].hour == 0

    def test_a_naive_evening_stamp_keeps_its_own_day_on_a_SESSION_basis(self):
        """Where the normalize has to happen BEFORE the day_start arithmetic.

        On a basis whose `day_start` is zero the trailing normalize hides a
        missing leading one, so `NYSE_SESSION` cannot tell the two apart and
        the test above passes either way — it survived that mutation. A
        `CME_TRADE_DATE` day opens 17:00 CT the previous afternoon: carry an
        18:00 time-of-day into that arithmetic and a naive label that already
        named 2024-07-15 comes back as 2024-07-16. The day moves, silently,
        which is the failure this module exists to stop.
        """
        pd = pytest.importorskip("pandas")
        got = civil_day_index(pd.to_datetime(["2024-07-15 18:00:00"]), Basis.CME_TRADE_DATE)
        assert got[0].date() == dt.date(2024, 7, 15)

    def test_a_non_datetime_index_is_refused_with_its_dtype(self):
        """An object-dtype index of date strings has no zone to read."""
        pd = pytest.importorskip("pandas")
        with pytest.raises(TypeError, match="needs a DatetimeIndex"):
            civil_day_index(pd.Index(["2024-07-18"]), Basis.NYSE_SESSION)

    def test_an_empty_index_answers_empty(self):
        pd = pytest.importorskip("pandas")
        got = civil_day_index(pd.DatetimeIndex([]), Basis.NYSE_SESSION)
        assert len(got) == 0

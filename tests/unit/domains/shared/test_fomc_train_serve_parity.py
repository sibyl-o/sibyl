"""Serving must compute the calendar features the way TRAINING computed them.

`days_to_fomc` and `is_fomc_week` are both in the deployed posterior's
`feature_names`. Two implementations produce them and they do not agree.

TRAINING — `bayesian/train_economics_v3.R`, on civil dates with no timezone
anywhere in the computation::

    future_fomc <- FOMC_DATES[FOMC_DATES >= d]                # INCLUSIVE
    days_to_fomc <- min(30, as.numeric(min(future_fomc) - d))
    d_week <- format(d, "%G-%V")                              # ISO week of the DATE
    is_fomc_week <- d_week %in% format(FOMC_DATES, "%G-%V")

So on the meeting day itself the model was trained on ``days_to_fomc = 0`` for
the *whole civil day*, and on the ISO week of that civil date.

SERVING — `domains/shared/calendar.py`, on UTC instants::

    for fomc in _FOMC_DATES:
        if fomc > dt:                                          # STRICT
            return min(int((fomc - dt).total_seconds() / 86400.0), 30)
    return 30                                                  # _MAX_DAYS

    dt_week = dt.isocalendar()[:2]                             # ISO week of the INSTANT

Two divergences follow, and this file measures both before fixing either.

**The statement window.** The meeting instants are 18:00 UTC — 2pm ET. The strict
``>`` steps past the meeting the moment the statement lands, and with no successor
inside 30 days the function falls through to its 30-day cap. So from 2pm ET until
midnight ET the model is told the FOMC is a month away, during the six most
information-rich hours of the quarter, and ``30`` is in-distribution in training
with the opposite meaning.

**The Sunday-evening window.** ``dt.isocalendar()`` reads the UTC instant, so
between 20:00 ET Sunday and midnight ET the UTC clock has already rolled into
Monday and ``is_fomc_week`` flips a week early.

This is not the same situation as the equities and crypto feature defects. Those
are train/serve *consistent* — the model learned a corrupted column and is served
the same corrupted column, so correcting serving alone would create a new skew and
needs a retrain. Here training and serving already disagree, and serving is what
diverges: it feeds values that never occurred at that point in the training
distribution. Aligning serving to training moves live inputs back INTO that
distribution, so the skew decreases and no retrain is required.

The precondition for that argument is that serving reproduces training's contract
exactly rather than being rewritten to whatever looks correct. That is what these
tests pin.

NOT settled here, deliberately: the two calendars disagree about which days are
meetings at all. R carries 2026-05-06 and 2026-12-16; Python carries 2026-04-29
and 2026-12-09. One of them is wrong and in use. Both agree on 2026-09-16, so the
next meeting is unaffected and the basis fix is safe to ship without it — but it
is a separate defect and is recorded as one.
"""

from __future__ import annotations

import datetime as dt

import pytest

from sibyl.domains.shared.calendar import (
    CPI_DATES,
    FOMC_DATES,
    CalendarContract,
    days_until_next_cpi,
    days_until_next_fomc,
    hours_since_last_fomc,
    is_fomc_week,
)

# The contract under test: the economics posterior was trained in R, on civil
# dates. Crypto's contract is INSTANT and is exercised separately, because its
# model WAS trained on the instant semantics and must not move.
ECON = CalendarContract.ET_CIVIL_DAY

UTC = dt.UTC
ET = "America/New_York"

# The next meeting. Both calendars agree on it, so it is the one the Sep 16
# deadline turns on.
SEP16 = dt.date(2026, 9, 16)


def _et_day(instant: dt.datetime) -> dt.date:
    from zoneinfo import ZoneInfo

    return instant.astimezone(ZoneInfo(ET)).date()


def _training_days_to_fomc(day: dt.date) -> int:
    """`train_economics_v3.R` lines 264-265, transcribed. Inclusive, whole-day."""
    meeting_days = sorted({_et_day(f) for f in FOMC_DATES})
    future = [m for m in meeting_days if m >= day]
    return min(30, (future[0] - day).days) if future else 30


def _training_is_fomc_week(day: dt.date) -> bool:
    """`train_economics_v3.R` line 267, transcribed. ISO week of the civil date."""
    weeks = {_et_day(f).isocalendar()[:2] for f in FOMC_DATES}
    return day.isocalendar()[:2] in weeks


def _training_days_to_cpi(day: dt.date) -> int:
    """`train_economics_v3.R` lines 270-271, transcribed. Inclusive, whole-day."""
    release_days = sorted({_et_day(c) for c in CPI_DATES})
    future = [m for m in release_days if m >= day]
    return min(30, (future[0] - day).days) if future else 30


def _training_post_fomc_hours(day: dt.date) -> float:
    """`train_economics_v3.R` lines 272-276, transcribed.

    ``difftime`` between two R ``Date`` objects is always a whole multiple of 24,
    which is why this is ``* 24.0`` and not an elapsed-time count.
    """
    meeting_days = sorted({_et_day(f) for f in FOMC_DATES})
    past = [m for m in meeting_days if m <= day]
    return min((day - past[-1]).days * 24.0, 720.0) if past else 720.0


def _grid(day: dt.date) -> list[dt.datetime]:
    """Every hour of one ET civil day, as UTC instants."""
    from zoneinfo import ZoneInfo

    start = dt.datetime.combine(day, dt.time(0, 0), tzinfo=ZoneInfo(ET))
    return [(start + dt.timedelta(hours=h)).astimezone(UTC) for h in range(24)]


class TestTheMeetingDayMustReadZeroAllDay:
    """The named input from the audit, and the reason this has a deadline."""

    def test_training_says_zero_for_the_whole_civil_day(self):
        assert _training_days_to_fomc(SEP16) == 0

    @pytest.mark.parametrize("hour_et", list(range(24)))
    def test_serving_agrees_at_every_hour_of_the_meeting_day(self, hour_et):
        instant = _grid(SEP16)[hour_et]
        assert days_until_next_fomc(instant, contract=ECON) == _training_days_to_fomc(SEP16), (
            f"at {hour_et:02d}:00 ET on the meeting day serving returns "
            f"{days_until_next_fomc(instant, contract=ECON)} where training returns 0. The strict "
            "`>` steps past the meeting when the statement lands at 14:00 ET."
        )

    def test_the_statement_hour_is_the_one_that_used_to_break(self):
        """14:00 ET is 18:00 UTC — the exact instant the meeting timestamp holds."""
        instant = _grid(SEP16)[14]
        assert days_until_next_fomc(instant, contract=ECON) == 0


class TestNoDivergenceAnywhereAcrossTheYear:
    """A whole-year sweep, not just the meeting day. A fix that special-cases the
    meeting and leaves the surrounding days wrong would pass the tests above."""

    def _days(self) -> list[dt.date]:
        d, out = dt.date(2026, 1, 1), []
        while d < dt.date(2027, 1, 1):
            out.append(d)
            d += dt.timedelta(days=1)
        return out

    def test_days_to_fomc_matches_training_at_every_hour_of_every_day(self):
        bad = []
        for day in self._days():
            want = _training_days_to_fomc(day)
            for instant in _grid(day):
                got = days_until_next_fomc(instant, contract=ECON)
                if got != want:
                    bad.append((instant.isoformat(), got, want))
        assert not bad, f"{len(bad)} divergent (instant, serving, training); first 5: {bad[:5]}"

    def test_is_fomc_week_matches_training_at_every_hour_of_every_day(self):
        """The Sunday-evening window: after 20:00 ET the UTC clock has rolled into
        Monday, so an instant-based ISO week flips a week early."""
        bad = []
        for day in self._days():
            want = _training_is_fomc_week(day)
            for instant in _grid(day):
                got = bool(is_fomc_week(instant, contract=ECON))
                if got != want:
                    bad.append((instant.isoformat(), got, want))
        assert not bad, f"{len(bad)} divergent (instant, serving, training); first 5: {bad[:5]}"

    def test_days_to_cpi_matches_training_at_every_hour_of_every_day(self):
        """Panel review: `days_until_next_cpi`'s civil-day branch had no test at
        all, so swapping its `>=` for `>` — or pointing it at `_FOMC_DATES` —
        survived the whole suite. It is not in the deployed posterior's
        feature_names, but `features.py` emits it and an R-trained v4 would
        consume it against an unverified contract."""
        bad = []
        for day in self._days():
            want = _training_days_to_cpi(day)
            for instant in _grid(day):
                got = days_until_next_cpi(instant, contract=ECON)
                if got != want:
                    bad.append((instant.isoformat(), got, want))
        assert not bad, f"{len(bad)} divergent (instant, serving, training); first 5: {bad[:5]}"

    def test_post_fomc_hours_matches_training_at_every_hour_of_every_day(self):
        """Same gap: one assertion at one instant (`0.0` on the meeting day) let
        `* 24.0` become `* 23.0`, or the 720 cap move, without going red."""
        bad = []
        for day in self._days():
            want = _training_post_fomc_hours(day)
            for instant in _grid(day):
                got = hours_since_last_fomc(instant, contract=ECON)
                if got != want:
                    bad.append((instant.isoformat(), got, want))
        assert not bad, f"{len(bad)} divergent (instant, serving, training); first 5: {bad[:5]}"

    def test_the_civil_day_contract_is_whole_day_for_all_four_functions(self):
        """Every value the R trainer produced was constant across a civil day,
        because R had no clock. A function that varies by hour is not on the
        trained contract even if it happens to match at the hour a test picks."""
        for day in (SEP16, dt.date(2026, 9, 15), dt.date(2026, 3, 11)):
            grid = _grid(day)
            for fn in (days_until_next_fomc, days_until_next_cpi, hours_since_last_fomc):
                vals = {fn(i, contract=ECON) for i in grid}
                assert len(vals) == 1, f"{fn.__name__} on {day} produced {vals}"
            assert len({bool(is_fomc_week(i, contract=ECON)) for i in grid}) == 1


class TestTheSundayEveningWindowSpecifically:
    """The discriminating Sunday is the one BEFORE a meeting week, after 20:00 ET.

    An earlier version of this test used 2026-09-06 21:00 ET. That instant is
    False under both contracts — 2026-09-06 is not in a meeting week and neither
    is the UTC Monday it rolls into — so the test could not fail under the bug it
    names. The Sunday that discriminates is 2026-09-13: its own ISO week is 37,
    but 21:00 ET is already Monday 2026-09-14 in UTC, which is ISO week 38, the
    week of the Sep 16 meeting. INSTANT says True a week early; training says
    False.
    """

    from zoneinfo import ZoneInfo

    SUNDAY_BEFORE_MEETING_WEEK = dt.datetime(2026, 9, 13, 21, 0, tzinfo=ZoneInfo(ET)).astimezone(
        UTC
    )

    def test_a_sunday_evening_instant_reads_the_sunday_not_the_monday(self):
        sun = self.SUNDAY_BEFORE_MEETING_WEEK
        assert _et_day(sun) == dt.date(2026, 9, 13)
        assert sun.date() == dt.date(2026, 9, 14), "the UTC clock must have rolled to Monday"
        assert bool(is_fomc_week(sun, contract=ECON)) == _training_is_fomc_week(
            dt.date(2026, 9, 13)
        )

    def test_and_that_instant_is_one_the_two_contracts_disagree_on(self):
        """Without this, the test above passes on any instant where the bug is
        invisible — which is how it was originally written."""
        sun = self.SUNDAY_BEFORE_MEETING_WEEK
        assert bool(is_fomc_week(sun, contract=ECON)) is False
        assert bool(is_fomc_week(sun, contract=CalendarContract.INSTANT)) is True


class TestTheContractIsWholeDayNotElapsedTime:
    """Whether whole-civil-day granularity is the RIGHT semantics is a separate
    question — the market reprices within minutes of a statement, so an
    elapsed-time feature would plausibly be better. But redefining the feature
    changes the posterior's input distribution and requires a retrain and a new
    model version. This test pins the deadline fix to restoring the trained
    contract rather than improving on it."""

    def test_every_hour_of_a_day_gives_the_same_answer(self):
        for day in (SEP16, dt.date(2026, 9, 15), dt.date(2026, 10, 28)):
            vals = {days_until_next_fomc(i, contract=ECON) for i in _grid(day)}
            assert len(vals) == 1, f"{day} produced {vals}; the trained feature is whole-day"


class TestTheOtherContractMustNotMove:
    """The safety half. Crypto's trainer builds features through the same Python
    extractor these functions serve, so crypto is train/serve CONSISTENT on the
    instant semantics and ``days_to_fomc`` is in the deployed crypto_v16b feature
    list. Realigning it to the civil-day contract would hand that model a
    distribution it never saw — creating a skew rather than removing one, which is
    the trap the equities and crypto feature defects sit in.

    So ``INSTANT`` must reproduce the pre-change behaviour exactly.
    """

    INSTANT = CalendarContract.INSTANT

    def _legacy_days(self, instant: dt.datetime) -> int:
        """The original implementation, transcribed."""
        for fomc in FOMC_DATES:
            if fomc > instant:
                return min(int((fomc - instant).total_seconds() / 86400.0), 30)
        return 30

    def _legacy_week(self, instant: dt.datetime) -> bool:
        wk = instant.isocalendar()[:2]
        return any(f.isocalendar()[:2] == wk for f in FOMC_DATES)

    def test_instant_days_to_fomc_is_unchanged_across_the_year(self):
        d, bad = dt.date(2026, 1, 1), []
        while d < dt.date(2027, 1, 1):
            for i in _grid(d):
                got, want = days_until_next_fomc(i, contract=self.INSTANT), self._legacy_days(i)
                if got != want:
                    bad.append((i.isoformat(), got, want))
            d += dt.timedelta(days=1)
        assert not bad, f"crypto's trained contract moved at {len(bad)} instants: {bad[:5]}"

    def test_instant_is_fomc_week_is_unchanged_across_the_year(self):
        d, bad = dt.date(2026, 1, 1), []
        while d < dt.date(2027, 1, 1):
            for i in _grid(d):
                got, want = bool(is_fomc_week(i, contract=self.INSTANT)), self._legacy_week(i)
                if got != want:
                    bad.append((i.isoformat(), got, want))
            d += dt.timedelta(days=1)
        assert not bad, f"crypto's trained contract moved at {len(bad)} instants: {bad[:5]}"

    def _legacy_cpi(self, instant: dt.datetime) -> int:
        """The original `days_until_next_cpi`, transcribed."""
        for cpi in CPI_DATES:
            if cpi > instant:
                return min(int((cpi - instant).total_seconds() / 86400.0), 30)
        return 30

    def _legacy_hours(self, instant: dt.datetime) -> float:
        """The original `hours_since_last_fomc`, transcribed."""
        last = None
        for fomc in FOMC_DATES:
            if fomc <= instant:
                last = fomc
            else:
                break
        if last is None:
            return 720.0
        return min((instant - last).total_seconds() / 3600.0, 720.0)

    def test_instant_days_to_cpi_is_unchanged_across_the_year(self):
        """C5 claimed byte-identity for all four functions; the sweeps only
        covered two. These close it."""
        d, bad = dt.date(2026, 1, 1), []
        while d < dt.date(2027, 1, 1):
            for i in _grid(d):
                got, want = days_until_next_cpi(i, contract=self.INSTANT), self._legacy_cpi(i)
                if got != want:
                    bad.append((i.isoformat(), got, want))
            d += dt.timedelta(days=1)
        assert not bad, f"crypto's trained contract moved at {len(bad)} instants: {bad[:5]}"

    def test_instant_post_fomc_hours_is_unchanged_across_the_year(self):
        d, bad = dt.date(2026, 1, 1), []
        while d < dt.date(2027, 1, 1):
            for i in _grid(d):
                got, want = hours_since_last_fomc(i, contract=self.INSTANT), self._legacy_hours(i)
                if got != want:
                    bad.append((i.isoformat(), got, want))
            d += dt.timedelta(days=1)
        assert not bad, f"crypto's trained contract moved at {len(bad)} instants: {bad[:5]}"

    def test_the_two_contracts_genuinely_disagree(self):
        """If these ever agree everywhere, the enum has become decorative and one
        of the two models is being served the other's features."""
        differ = 0
        d = dt.date(2026, 1, 1)
        while d < dt.date(2027, 1, 1):
            for i in _grid(d):
                if days_until_next_fomc(i, contract=ECON) != days_until_next_fomc(
                    i, contract=self.INSTANT
                ):
                    differ += 1
            d += dt.timedelta(days=1)
        assert differ > 1000, f"only {differ} instants differ; the contracts have collapsed"


class TestTheContractKeywordIsRequired:
    """No default. A default would silently hand one model the other's contract,
    which is the defect the enum exists to make unwriteable by accident."""

    def test_calling_without_a_contract_raises(self):
        with pytest.raises(TypeError):
            days_until_next_fomc(dt.datetime(2026, 9, 16, 18, 0, tzinfo=UTC))  # type: ignore[call-arg]

    def test_is_fomc_week_too(self):
        with pytest.raises(TypeError):
            is_fomc_week(dt.datetime(2026, 9, 16, 18, 0, tzinfo=UTC))  # type: ignore[call-arg]


# Every function that takes a contract, so the fail-closed tests below cannot
# drift out of step with the module by covering only two of four.
_CONTRACT_FUNCS = [days_until_next_fomc, hours_since_last_fomc, is_fomc_week, days_until_next_cpi]


class TestMisSpecifyingTheContractAlsoFailsClosed:
    """Omission was already a TypeError; mis-specification was not.

    Panel review found the gap: every function branched ``if contract is
    ET_CIVIL_DAY: ... else: <INSTANT>``, so ``contract="et_civil_day"`` — the
    enum's own ``.value``, and an entirely plausible thing to arrive from a config
    string or a copied log line — silently took crypto's contract and returned a
    confident number computed for the wrong model. Measured before the fix:
    ``days_until_next_fomc(2026-09-16 22:00 UTC, contract="et_civil_day")``
    returned 30 where the member returns 0.
    """

    STATEMENT_EVENING = dt.datetime(2026, 9, 16, 22, 0, tzinfo=UTC)

    @pytest.mark.parametrize("fn", _CONTRACT_FUNCS, ids=lambda f: f.__name__)
    @pytest.mark.parametrize("bad", ["et_civil_day", "instant", None, 0, True])
    def test_a_non_member_raises_rather_than_picking_a_branch(self, fn, bad):
        with pytest.raises(TypeError):
            fn(self.STATEMENT_EVENING, contract=bad)

    def test_the_value_string_would_otherwise_have_returned_the_wrong_model_number(self):
        """Names the exact regression: the string and the member must not agree."""
        assert days_until_next_fomc(self.STATEMENT_EVENING, contract=ECON) == 0
        with pytest.raises(TypeError):
            days_until_next_fomc(self.STATEMENT_EVENING, contract=ECON.value)

    NAIVE = dt.datetime(2026, 9, 16, 22, 0)

    @pytest.mark.parametrize("fn", _CONTRACT_FUNCS, ids=lambda f: f.__name__)
    def test_a_naive_datetime_raises_under_the_civil_day_contract(self, fn):
        """The civil-day branch calls ``astimezone``, which reads a naive datetime
        in the HOST's timezone — so the served feature would depend on where the
        daemon runs, and would differ between a UTC host and an ET one. Every
        other path in this module has always rejected naive input by comparing it
        against aware constants, so this branch is made to reject it too rather
        than become the one place that guesses."""
        with pytest.raises((TypeError, ValueError)):
            fn(self.NAIVE, contract=CalendarContract.ET_CIVIL_DAY)

    @pytest.mark.parametrize(
        "fn",
        [days_until_next_fomc, hours_since_last_fomc, days_until_next_cpi],
        ids=lambda f: f.__name__,
    )
    def test_naive_input_still_raises_under_instant_where_it_always_did(self, fn):
        """Crypto's contract is frozen, so this pins the pre-existing behaviour
        rather than changing it: these three compare ``dt`` against aware module
        constants and raise on naive input."""
        with pytest.raises(TypeError):
            fn(self.NAIVE, contract=CalendarContract.INSTANT)

    def test_is_fomc_week_under_instant_is_the_documented_exception(self):
        """``is_fomc_week``/INSTANT only reads ``dt.isocalendar()``, so it never
        compares against an aware value and a naive datetime goes through. That
        is PRE-EXISTING — the pre-change implementation did exactly the same — and
        crypto_v16b is served through this branch, so tightening it here would
        move a frozen contract for an out-of-contract input. Pinned as a known
        asymmetry, to be closed at the next crypto retrain rather than silently.
        """
        assert is_fomc_week(self.NAIVE, contract=CalendarContract.INSTANT) in (True, False)


class TestTheConsumersActuallyUseTheirOwnContract:
    """Mutation testing found this gap, and it was the important one.

    Every test above exercises ``calendar.py`` directly, so reverting the
    ECONOMICS extractor to the instant contract — undoing the entire fix — left
    all of them green. A contract nothing is verified to USE is decoration.

    These two tests reach through each domain's own feature builder, which is what
    the live path calls, and pin that each gets the contract its model was trained
    on. They are deliberately the same instant, because that instant is exactly
    where the two contracts disagree.
    """

    STATEMENT_EVENING = dt.datetime(2026, 9, 16, 22, 0, tzinfo=UTC)  # 18:00 ET, post-statement

    def test_economics_serves_the_R_trained_civil_day_value(self):
        from sibyl.domains.economics.features import EconomicsFeatureExtractor

        got = EconomicsFeatureExtractor._calendar_features(
            EconomicsFeatureExtractor.__new__(EconomicsFeatureExtractor),
            self.STATEMENT_EVENING,
        )
        assert got["days_to_fomc"] == 0.0, (
            f"economics served days_to_fomc={got['days_to_fomc']} four hours after the "
            "statement; the R-trained posterior expects 0 for the whole civil day"
        )
        assert got["post_fomc_hours"] == 0.0, (
            "R's difftime between two Dates is a multiple of 24, so the meeting day "
            "is 0.0 all day rather than a count rising from 14:00 ET"
        )
        assert got["days_to_cpi"] == float(_training_days_to_cpi(SEP16)), (
            "the extractor must put days_to_cpi on the civil-day contract too; at "
            "this instant the instant contract gives 26 (truncated elapsed days) "
            "where training gives 27 (whole civil days)"
        )

    def test_crypto_still_serves_its_own_instant_value(self):
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

        got = CryptoFeatureExtractor._event_calendar_features(
            CryptoFeatureExtractor.__new__(CryptoFeatureExtractor),
            self.STATEMENT_EVENING,
        )
        assert got["days_to_fomc"] == 30.0, (
            "crypto_v16b was trained through this extractor on the instant contract, "
            "so this value must NOT move until crypto retrains"
        )

    def test_and_so_the_two_domains_disagree_at_this_instant(self):
        """The disagreement is the evidence that each is on its own contract. If
        these ever match, one of them has been handed the other's features."""
        from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor
        from sibyl.domains.economics.features import EconomicsFeatureExtractor

        econ = EconomicsFeatureExtractor._calendar_features(
            EconomicsFeatureExtractor.__new__(EconomicsFeatureExtractor), self.STATEMENT_EVENING
        )
        crypto = CryptoFeatureExtractor._event_calendar_features(
            CryptoFeatureExtractor.__new__(CryptoFeatureExtractor), self.STATEMENT_EVENING
        )
        assert econ["days_to_fomc"] != crypto["days_to_fomc"]


class _Unanswerable(dt.tzinfo):
    """A tzinfo that declines to place its datetime on a timeline.

    ``datetime.tzinfo is not None`` is therefore TRUE while ``utcoffset()`` is
    ``None`` — the input a guard written as ``if dt.tzinfo is None`` admits and a
    guard written as ``or dt.utcoffset() is None`` rejects. It exists to prove the
    two guards below agree on the awkward input rather than only the easy one.
    """

    def utcoffset(self, _dt: dt.datetime | None) -> dt.timedelta | None:
        return None

    def tzname(self, _dt: dt.datetime | None) -> str | None:
        return None

    def dst(self, _dt: dt.datetime | None) -> dt.timedelta | None:
        return None


class TestTheEasternDayNamesItsBasis:
    """ADR-029: a civil day names the calendar it belongs to, at the point of
    decision. ``_et_day`` derived one with a bare ``astimezone(_ET).date()`` — a
    correct value carrying no statement of which calendar produced it, which is
    precisely the shape ``scripts/check_civil_day_basis.py`` ratchets against. It
    now routes through ``civil_day(dt, Basis.KALSHI_ET)``.

    The honest thing to say about this change is that it moves NO value. There is
    no instant at which the old and new derivations differ, and that is provable
    rather than merely unobserved: ``KALSHI_ET`` is ``_Rule(America/New_York,
    timedelta(0))``, so ``civil_day`` reduces to ``(local - 0).date()`` — the
    expression it replaced, term for term. The sweeps below are the empirical half
    of that argument; the reduction is the reason they can be trusted between
    their sample points.

    What DOES discriminate is the basis, and that is what these tests are for. A
    wrong member changes real values (``VENUE_UTC``, ``CME_TRADE_DATE``), and one
    wrong member — ``NYSE_SESSION`` — shares ``KALSHI_ET``'s rule exactly and so
    changes nothing any value test could see. That one is pinned by identity.
    """

    # 21:00 ET on the meeting day: the UTC clock has already rolled to the 17th
    # while Eastern is still on the 16th. Every basis disagreement this module
    # could suffer is visible here, and `STATEMENT_EVENING` (22:00 UTC = 18:00 ET)
    # is NOT — both bases read the 16th there.
    ROLLED_OVER = dt.datetime(2026, 9, 17, 1, 0, tzinfo=UTC)

    def test_the_basis_is_the_eastern_civil_day_member(self):
        """The naming, pinned as naming.

        ``NYSE_SESSION`` is ``_Rule(_ET)`` too, so swapping it in changes no value
        anywhere and every other test in this file stays green. Only identity
        catches it. Per ADR-029 R3 the basis follows the SUBJECT: these features
        feed a Kalshi economics contract, not an NYSE trading session.
        """
        from sibyl.civil import Basis
        from sibyl.domains.shared.calendar import _FOMC_BASIS

        assert _FOMC_BASIS is Basis.KALSHI_ET

    def test_the_routed_derivation_equals_the_one_it_replaced(self):
        """Four years, hourly. The pre-change expression is transcribed here, so
        this compares the contract against the code it replaced rather than
        against itself."""
        from zoneinfo import ZoneInfo

        from sibyl.domains.shared.calendar import _et_day as production

        et = ZoneInfo(ET)
        i, end, n, bad = (
            dt.datetime(2024, 1, 1, tzinfo=UTC),
            dt.datetime(2028, 1, 1, tzinfo=UTC),
            0,
            [],
        )
        while i < end:
            n += 1
            if production(i) != i.astimezone(et).date():  # the pre-change expression
                bad.append(i)
            i += dt.timedelta(hours=1)
        assert n > 35_000, f"sweep degenerated to {n} instants"
        assert not bad, f"{len(bad)} instant(s) moved, first {bad[:3]}"

    @pytest.mark.parametrize(
        ("label", "around"),
        [
            ("spring forward", dt.datetime(2026, 3, 8, tzinfo=UTC)),
            ("fall back", dt.datetime(2026, 11, 1, tzinfo=UTC)),
        ],
    )
    def test_the_dst_transitions_move_no_day_either(self, label, around):
        """Minute resolution across both 2026 transitions. An hourly sweep can
        step over a 23-hour day's missing hour; this cannot."""
        from zoneinfo import ZoneInfo

        from sibyl.domains.shared.calendar import _et_day as production

        et = ZoneInfo(ET)
        i, end, bad = around - dt.timedelta(days=1), around + dt.timedelta(days=2), []
        while i < end:
            if production(i) != i.astimezone(et).date():
                bad.append(i)
            i += dt.timedelta(minutes=1)
        assert not bad, f"{label}: {len(bad)} instant(s) moved, first {bad[:3]}"

    def test_a_different_basis_would_genuinely_change_the_day(self):
        """Without this the basis argument could be anything and nothing would
        notice. Three of the five members answer differently at this instant."""
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        assert _et_day(self.ROLLED_OVER) == dt.date(2026, 9, 16)
        assert civil_day(self.ROLLED_OVER, Basis.VENUE_UTC) == dt.date(2026, 9, 17)
        assert civil_day(self.ROLLED_OVER, Basis.INTERNAL_UTC) == dt.date(2026, 9, 17)
        assert civil_day(self.ROLLED_OVER, Basis.CME_TRADE_DATE) == dt.date(2026, 9, 17)

    def test_the_wrong_basis_would_reach_the_served_feature(self):
        """And the damage is not confined to a helper: on the meeting day itself a
        UTC basis reads 21:00 ET as the 17th, so ``days_to_fomc`` serves 30 — the
        cap, meaning 'a month away' — during the hours the statement is newest.
        That is the same wrong number this PR exists to remove, arriving by a
        different route."""
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared import calendar as cal

        assert days_until_next_fomc(self.ROLLED_OVER, contract=ECON) == 0
        utc_day = civil_day(self.ROLLED_OVER, Basis.VENUE_UTC)
        meetings = sorted({_et_day(f) for f in FOMC_DATES})
        future = [m for m in meetings if m >= utc_day]
        under_utc = min(30, (future[0] - utc_day).days) if future else 30
        assert under_utc == 30, "the wrong basis must be visible in the served value"
        assert cal._FOMC_BASIS is not Basis.VENUE_UTC

    NAIVE_INPUTS = [
        dt.datetime(2026, 9, 16, 22, 0),
        dt.datetime(2026, 9, 17, 1, 0),
        dt.datetime(2026, 3, 8, 2, 30),  # inside the spring-forward gap
        dt.datetime(2026, 9, 16, 22, 0, tzinfo=_Unanswerable()),
    ]

    @pytest.mark.parametrize("naive", NAIVE_INPUTS, ids=lambda d: d.isoformat())
    def test_the_local_guard_and_the_contract_refuse_the_same_inputs(self, naive):
        """``_et_day`` keeps its own guard because its message is domain-specific
        — a served feature must not depend on which host the daemon runs on — and
        that makes ``civil_day``'s guard unreachable from here. Unreachable is
        fine; DIVERGENT would not be. This pins that the two refuse the same set,
        so dropping either one later is a no-op rather than a silent widening.
        """
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        with pytest.raises(ValueError):
            _et_day(naive)
        with pytest.raises(ValueError):
            civil_day(naive, Basis.KALSHI_ET)

    @pytest.mark.parametrize(
        "aware",
        [
            dt.datetime(2026, 9, 17, 1, 0, tzinfo=UTC),
            dt.datetime(2026, 9, 16, 18, 0, tzinfo=UTC),
            dt.datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
        ],
        ids=lambda d: d.isoformat(),
    )
    def test_and_they_accept_the_same_inputs_too(self, aware):
        """The other direction. A guard pair can agree on what to reject and still
        disagree on what to accept; only both halves make them the same predicate.
        """
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        assert _et_day(aware) == civil_day(aware, Basis.KALSHI_ET)

    def test_the_ratchet_records_no_unnamed_derivation_in_this_module(self):
        """The gate this fold answers to, run on the real file.

        ``check_civil_day_basis.py`` reported
        ``NEW src/sibyl/domains/shared/calendar.py:189 [.date()]`` for the
        expression this test class is about. Asserting on the module's findings
        directly means the fold cannot be reverted while the suite stays green.
        """
        import sys
        from pathlib import Path

        root = Path(__file__).resolve().parents[4]
        sys.path.insert(0, str(root / "scripts"))
        try:
            from check_civil_day_basis import scan
        finally:
            sys.path.pop(0)

        findings, broken = scan(root)
        assert not broken, broken
        here = [
            f
            for f in findings
            if f.path == "src/sibyl/domains/shared/calendar.py" and f.rule == ".date()"
        ]
        assert not here, f"unnamed civil-day derivation(s) back in calendar.py: {here}"

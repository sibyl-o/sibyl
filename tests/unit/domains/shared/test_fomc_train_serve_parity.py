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
from zoneinfo import ZoneInfo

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
    changes nothing any value test could see. That one is pinned by identity, on
    the CALL rather than on the constant: panel round 3 measured that swapping
    the call site alone left all 87 tests green.

    Two claims an earlier version of this class made are gone, because they were
    false and the tests did not notice. It said the local and contract guards
    were "the same predicate" — they are, for any plain ``datetime``, and are not
    for a subclass that overrides ``utcoffset()``
    (:meth:`test_where_the_two_guards_genuinely_part_company`). And it said a
    test "pins that in both directions" while asserting only ``ValueError``,
    which let three separate weakenings of the local guard through. What pins it
    is ``match=`` on the wording, since each layer raises in its own words.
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
        from sibyl.domains.shared.calendar import _CALENDAR_BASIS

        assert _CALENDAR_BASIS is Basis.KALSHI_ET

    def test_et_day_actually_passes_that_basis_to_the_contract(self):
        """Pinning the constant is not pinning the CALL, and panel review round 3
        found the difference: `_et_day` can read
        ``civil_day(dt, Basis.NYSE_SESSION)`` while ``_CALENDAR_BASIS`` still says
        ``KALSHI_ET``, and because the two members share a ``_Rule`` every value
        test, the four-year sweep and the ratchet all stay green. Measured: that
        mutation passed 87/87.

        So assert the argument that reaches the contract, not the constant that
        is supposed to supply it.
        """
        from unittest.mock import patch

        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared import calendar as cal

        with patch.object(cal, "civil_day", wraps=civil_day) as spy:
            cal._et_day(self.ROLLED_OVER)
        assert spy.call_count == 1
        instant, basis = self._spy_args(spy)
        assert basis is cal._CALENDAR_BASIS
        assert basis is Basis.KALSHI_ET
        # Round 4: the spy looked only at the basis, so
        # `civil_day(dt.replace(tzinfo=UTC), ...)` sailed through it. That
        # mutation moves a served day for any already-localized instant near the
        # UTC date line, and only one unrelated test happened to catch it.
        assert instant is self.ROLLED_OVER, "the instant must reach the contract unaltered"

    @staticmethod
    def _spy_args(spy):
        """`(instant, basis)` however the call was spelled.

        Round 4 found a FALSE RED: reading `call_args.args[1]` made the
        behaviour-preserving `civil_day(dt, basis=...)` fail the suite. A test
        that punishes a no-op refactor gets edited out by the next person who
        hits it, which costs more than the coupling it was buying.
        """
        args, kwargs = spy.call_args.args, spy.call_args.kwargs
        instant = args[0] if args else kwargs["instant"]
        basis = args[1] if len(args) > 1 else kwargs["basis"]
        return instant, basis

    def test_and_the_call_reads_the_named_constant_rather_than_a_literal(self):
        """`civil_day(dt, Basis.KALSHI_ET)` written literally at the call site is
        invisible to an `is` assertion — the constant and the member are the same
        object — so the named constant could become dead code with the suite
        green. Measured in round 4: that mutation passed 95/95.

        Rebinding the module global and watching the argument follow is what
        distinguishes "reads the name" from "happens to equal it". ADR-029 R2 is
        about the name being there, so the name is what gets tested.
        """
        from unittest.mock import patch

        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared import calendar as cal

        with patch.object(cal, "_CALENDAR_BASIS", Basis.VENUE_UTC):
            with patch.object(cal, "civil_day", wraps=civil_day) as spy:
                got = cal._et_day(self.ROLLED_OVER)
            _instant, basis = self._spy_args(spy)
            assert basis is Basis.VENUE_UTC, "the call did not read _CALENDAR_BASIS"
            assert got == dt.date(2026, 9, 17), "and the rebind must reach the answer"

        assert cal._et_day(self.ROLLED_OVER) == dt.date(2026, 9, 16), "restored"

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
        assert cal._CALENDAR_BASIS is not Basis.VENUE_UTC

    # Every instant above lands on a whole second, and panel review round 3 found
    # what that hides: `civil_day(dt, VENUE_UTC if dt.microsecond else
    # _CALENDAR_BASIS)` moved a served value and still passed 87/87, because no
    # test ever handed the function a sub-second instant. Market data carries
    # them. 03:59:59.999999Z is 23:59:59.999999 ET on the 16th — the last
    # representable microsecond of the meeting day, and the one an off-by-a-tick
    # basis reads as the 17th.
    SUBSECOND = dt.datetime(2026, 9, 17, 3, 59, 59, 999999, tzinfo=UTC)

    def test_a_sub_second_instant_lands_on_the_same_day(self):
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        assert self.SUBSECOND.astimezone(ZoneInfo(ET)).date() == dt.date(2026, 9, 16)
        assert _et_day(self.SUBSECOND) == dt.date(2026, 9, 16)
        assert civil_day(self.SUBSECOND, Basis.VENUE_UTC) == dt.date(2026, 9, 17), (
            "the instant must be one a wrong basis gets wrong, or this proves nothing"
        )
        assert days_until_next_fomc(self.SUBSECOND, contract=ECON) == 0

    NAIVE_INPUTS = [
        dt.datetime(2026, 9, 16, 22, 0),
        dt.datetime(2026, 9, 17, 1, 0),
        dt.datetime(2026, 3, 8, 2, 30),  # inside the spring-forward gap
        dt.datetime(2026, 9, 17, 3, 59, 59, 999999),  # naive AND sub-second
    ]

    @pytest.mark.parametrize("naive", NAIVE_INPUTS, ids=lambda d: d.isoformat())
    def test_the_local_guard_refuses_naive_input_in_its_own_words(self, naive):
        """The local guard is kept only for its domain-specific message, so the
        message is the thing to pin. Round 3 measured three mutations that a bare
        ``pytest.raises(ValueError)`` let through, all 87/87 green: dropping the
        guard, weakening ``or`` to ``and``, and rewording the message.

        Round 4 found the half that was still missing. ``match=`` says what the
        message must CONTAIN; it never said what it must not, so a local message
        that copied the contract's own phrase kept every test green while
        destroying the property the match was buying. Both halves now.
        """
        from sibyl.domains.shared.calendar import _et_day

        with pytest.raises(ValueError, match="where the daemon runs") as exc:
            _et_day(naive)
        assert "carries no zone" not in str(exc.value), (
            "the two layers must stay distinguishable by their words, or the "
            "match= above stops meaning 'the local guard fired'"
        )

    @pytest.mark.parametrize("naive", NAIVE_INPUTS, ids=lambda d: d.isoformat())
    def test_and_the_contract_is_never_reached_for_naive_input(self, naive):
        """The layer property, pinned as a layer property rather than as copy.

        Round 4's sharpest finding: delete the local predicate, wrap the
        delegation in ``try/except ValueError`` and re-raise in the local words,
        and every message assertion above still passes — the local guard is gone
        and ``civil_day`` ran. Only "the contract was not called" says otherwise,
        and it keeps saying it after any rewording of either message.
        """
        from unittest.mock import patch

        from sibyl.domains.shared import calendar as cal

        with patch.object(cal, "civil_day") as contract:
            with pytest.raises(ValueError):
                cal._et_day(naive)
        assert contract.call_count == 0, "the local guard must refuse before delegating"

    def test_an_ambiguous_fold_instant_is_answered_not_refused(self):
        """`fold=1` — the repeated hour of a fall-back day. Every other input in
        this file is `fold=0`, and round 4 measured what that hid: adding
        ``or dt.fold`` to the local guard turned a servable instant into a
        ValueError and left all 95 tests green. 2026-11-01 01:30 ET happens
        twice; both occurrences are the same civil day, and both must be served.
        """
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        et = ZoneInfo(ET)
        first = dt.datetime(2026, 11, 1, 1, 30, tzinfo=et, fold=0)
        second = dt.datetime(2026, 11, 1, 1, 30, tzinfo=et, fold=1)
        assert first.utcoffset() != second.utcoffset(), (
            "this instant must actually be ambiguous, or the test proves nothing"
        )
        for ambiguous in (first, second):
            assert _et_day(ambiguous) == dt.date(2026, 11, 1)
            assert _et_day(ambiguous) == civil_day(ambiguous, Basis.KALSHI_ET)
            assert _et_day(ambiguous) == ambiguous.astimezone(et).date()

    def test_and_the_contract_refuses_the_same_input_in_different_words(self):
        """The guard below the local one. Keeping both is only safe while they
        agree on what to refuse; this is the half that would still fail if
        ``civil_day`` ever started guessing. The wording assertion is what makes
        the test above able to tell the two layers apart."""
        from sibyl.civil import Basis, civil_day

        for naive in self.NAIVE_INPUTS:
            with pytest.raises(ValueError, match="carries no zone") as exc:
                civil_day(naive, Basis.KALSHI_ET)
            assert "where the daemon runs" not in str(exc.value)

    def test_the_awkward_tzinfo_is_refused_by_the_local_guard_first(self):
        """A tzinfo that is present but declines to place the datetime. The local
        guard's second clause is the only thing that catches it BEFORE delegation
        — weaken ``or`` to ``and`` and this input reaches ``civil_day`` instead,
        which is the mutation the message assertion exists to catch."""
        from sibyl.domains.shared.calendar import _et_day

        unanswerable = dt.datetime(2026, 9, 16, 22, 0, tzinfo=_Unanswerable())
        assert unanswerable.tzinfo is not None, "must pass a `tzinfo is None` test"
        with pytest.raises(ValueError, match="where the daemon runs"):
            _et_day(unanswerable)

    @pytest.mark.parametrize(
        "aware",
        [
            dt.datetime(2026, 9, 17, 1, 0, tzinfo=UTC),
            dt.datetime(2026, 9, 16, 18, 0, tzinfo=UTC),
            dt.datetime(2026, 1, 1, 0, 0, tzinfo=UTC),
            dt.datetime(2026, 9, 17, 3, 59, 59, 999999, tzinfo=UTC),
            dt.datetime(2026, 9, 16, 22, 0, 0, 1, tzinfo=ZoneInfo("Asia/Tokyo")),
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

    def test_where_the_two_guards_genuinely_part_company(self):
        """The claim this replaces said the guards were the SAME predicate. Five
        panel legs showed that is false, and they are right: ``_et_day`` calls
        ``dt.utcoffset()`` — which a ``datetime`` subclass can override — while
        ``civil_day`` calls ``dt.tzinfo.utcoffset(dt)``, which it cannot.

        The INVARIANT pinned here is refusal, not which layer refuses. An
        earlier version asserted the contract's wording on ``_et_day``, which
        quietly made the WEAKER local predicate load-bearing: anyone tightening
        the local guard to match the contract would have been failed by a test
        for making the code better. Refusal is the property; the layer is an
        implementation detail and is recorded in a comment instead.
        """
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        class _Lying(dt.tzinfo):
            def utcoffset(self, _d):
                return None

            def tzname(self, _d):
                return None

            def dst(self, _d):
                return None

        class _Overriding(dt.datetime):
            def utcoffset(self):
                return dt.timedelta(0)

        odd = _Overriding(2026, 9, 17, 1, 0, tzinfo=_Lying())
        assert odd.utcoffset() == dt.timedelta(0), "the subclass override answers"
        assert odd.tzinfo.utcoffset(odd) is None, "its tzinfo does not"

        # The pre-change expression ANSWERED this input. `datetime.astimezone`
        # consults the subclass override, so it produced a date built on a claim
        # the zone itself denies. The exact value is CPython's business — on
        # 3.13.12 it is 2026-09-17 — so what is pinned is that a date came back
        # at all, which is the half that makes refusing an improvement. Pinning
        # the value would pin an interpreter detail to a trading invariant.
        assert isinstance(odd.astimezone(ZoneInfo(ET)).date(), dt.date)

        # Both refuse it now. Which one fires is deliberately not asserted.
        with pytest.raises(ValueError):
            civil_day(odd, Basis.KALSHI_ET)
        with pytest.raises(ValueError):
            _et_day(odd)

    def test_and_the_local_guard_is_the_stricter_one_in_the_other_direction(self):
        """The inverted subclass, which round 4 named and no test had covered.

        Here the override DENIES an offset its tzinfo would happily give. The
        local guard refuses; ``civil_day`` alone would have answered. So the two
        guards are not ordered — each is stricter somewhere — and the local one
        is doing real work rather than shadowing the contract. That is the
        strongest argument for keeping it, and it is the one that was missing.
        """
        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        class _Honest(dt.tzinfo):
            def utcoffset(self, _d):
                return dt.timedelta(0)

            def tzname(self, _d):
                return "X"

            def dst(self, _d):
                return dt.timedelta(0)

        class _Denying(dt.datetime):
            def utcoffset(self):
                return None

        odd = _Denying(2026, 9, 17, 1, 0, tzinfo=_Honest())
        assert odd.utcoffset() is None, "the subclass override denies"
        assert odd.tzinfo.utcoffset(odd) == dt.timedelta(0), "its tzinfo does not"

        with pytest.raises(ValueError, match="where the daemon runs"):
            _et_day(odd)
        # The contract, reached alone, answers it — so dropping the local guard
        # would START serving a day here rather than merely change a message.
        assert civil_day(odd, Basis.KALSHI_ET) == dt.date(2026, 9, 16)

    def test_the_subclass_a_caller_would_plausibly_hand_us_is_unaffected(self):
        """`pandas.Timestamp` IS a `datetime` subclass, and one panel leg rated
        the divergence above CRITICAL on the theory that a Timestamp could hit
        it. Measured instead of argued: a Timestamp's `utcoffset()` agrees with
        its `tzinfo`, so both guards accept it and both derivations agree.

        The name says "would plausibly hand us", not "does". No current call
        site passes one — the economics extractor types `as_of` as `datetime`,
        and equities, the domain that works in pandas, is on INSTANT and never
        reaches `_et_day`. An earlier version of this test claimed otherwise.

        `importorskip` because pandas is in the `nfl` extra, not core, so this
        test is evidence only where that extra is installed — which is why the
        subclass property above is ALSO tested with hand-built classes that need
        no dependency at all.
        """
        pd = pytest.importorskip("pandas")

        from sibyl.civil import Basis, civil_day
        from sibyl.domains.shared.calendar import _et_day

        for ts in (
            pd.Timestamp("2026-09-17T01:00:00Z"),
            pd.Timestamp("2026-09-16 23:59:59.999999", tz="America/New_York"),
        ):
            assert isinstance(ts, dt.datetime)
            assert ts.utcoffset() == ts.tzinfo.utcoffset(ts)
            assert _et_day(ts) == dt.date(2026, 9, 16)
            assert _et_day(ts) == civil_day(ts, Basis.KALSHI_ET)
            assert _et_day(ts) == ts.astimezone(ZoneInfo(ET)).date()

        with pytest.raises(ValueError, match="where the daemon runs"):
            _et_day(pd.Timestamp("2026-09-17T01:00:00"))  # naive

    MODULE = "src/sibyl/domains/shared/calendar.py"

    def test_the_ratchet_records_no_unnamed_derivation_in_this_module(self):
        """The gate this fold answers to, run on the real file.

        ``check_civil_day_basis.py`` reported
        ``NEW src/sibyl/domains/shared/calendar.py:189 [.date()]`` for the
        expression this test class is about. Asserting on the module's findings
        directly means the fold cannot be reverted while the suite stays green —
        reverting it turned this test red and the gate to exit 2.

        Scoped to THIS module on purpose. The repo-wide verdict is CI's job; a
        parity test that a stranger's unrelated new derivation can turn red would
        teach people to distrust it. The scan is asserted to have actually reached
        the file, so a rename cannot make this pass by finding nothing.

        And scoped in what it READS, not only in what it asserts. This used to run
        ``module.scan(root)`` over all of ``src/sibyl`` and ``scripts`` and then
        filter to one path — 3.4 s at ``-n 0`` on a quiet Mac (11.3 s beside a
        concurrent suite), and past the 60 s pytest-timeout in CI, whose runners
        share gmk's 16 cores with the production fleet (#2644's tz-utc job, run
        39688522431, 2026-10-21). The scanner's ``_Visitor`` is built per file
        and keeps no cross-file state, so this module's findings do not depend on
        any other file in the tree; a temp root holding only the real bytes of
        this module, at its real relative path, gets exactly the findings the
        repo-wide scan reported for it. The positive control below uses the same
        layout, so what it proves the scanner can see is what this test scans.
        """
        import importlib.util
        from pathlib import Path

        root = Path(__file__).resolve().parents[4]
        script = root / "scripts" / "check_civil_day_basis.py"
        assert script.is_file(), f"ratchet not found at {script} — fix the path, not the test"

        # Load by location rather than putting `scripts/` on `sys.path`, so an
        # import here cannot change what an unrelated later test resolves. The
        # `sys.modules` entry is required, not optional: `@dataclass` resolves
        # its own module through it, and without it building `Finding` dies with
        # `AttributeError: 'NoneType' object has no attribute '__dict__'`. It is
        # removed again so the name is not left behind for anyone else.
        import sys

        spec = importlib.util.spec_from_file_location("_civil_ratchet", script)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            findings, broken = self._scan_a_tree_holding_only_this_module(module, root)
            self._assert_the_scanner_can_see_this_file(module, root)
        finally:
            sys.modules.pop(spec.name, None)

        # The tree holds one file, so ANY broken entry is this module's.
        assert not broken, broken
        here = [f for f in findings if f.path == self.MODULE and f.rule == ".date()"]
        assert not here, f"unnamed civil-day derivation(s) back in calendar.py: {here}"

    def _scan_a_tree_holding_only_this_module(self, module, root, planted=None):
        """``module.scan`` over a temp root whose only source is this module.

        The real bytes, at the real relative path (the finding's ``path`` is the
        path relative to the scan root, so the string the assertions match on is
        unchanged), plus an empty ``scripts/`` because it is a SCAN_ROOT. The copy
        is checked byte-for-byte against the real file before scanning, so the
        clean verdict is about the module as committed and not about a stale or
        empty copy. ``planted`` is appended AFTER that check, for the positive
        control only.
        """
        import hashlib
        import shutil
        import tempfile
        from pathlib import Path

        real = root / self.MODULE
        assert real.is_file(), f"{self.MODULE} not found — fix MODULE, not the test"
        with tempfile.TemporaryDirectory() as tmp:
            probe_root = Path(tmp)
            target = probe_root / self.MODULE
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(real, target)
            assert (
                hashlib.sha256(target.read_bytes()).hexdigest()
                == hashlib.sha256(real.read_bytes()).hexdigest()
            )
            if planted is not None:
                with target.open("a") as fh:
                    fh.write(planted)
            (probe_root / "scripts").mkdir(exist_ok=True)
            return module.scan(probe_root)

    def _assert_the_scanner_can_see_this_file(self, module, root):
        """The positive control, and the load-bearing half of the test above.

        `findings` holds VIOLATIONS, not scanned files, so "no finding for
        calendar.py" is what a clean file and a never-scanned file look like
        alike. Three panel legs called the old non-vacuity check (`findings` is
        non-empty *somewhere*) inadequate and they were right: it would survive
        the scanner being pointed away from this path, this rule, or this tree.

        So scan a copy whose calendar.py carries a deliberately planted unnamed
        `.date()` and require it to be reported, under the same path string and
        the same rule name the clean assertion uses. The old check also had a
        latent false failure — it goes red the day the repo has zero findings
        anywhere, which is the day the ratchet has succeeded. This one does not.
        """
        planted_findings, planted_broken = self._scan_a_tree_holding_only_this_module(
            module, root, planted="\n\ndef _planted(x):\n    return x.astimezone(None).date()\n"
        )
        assert not planted_broken, planted_broken
        planted = [f for f in planted_findings if f.path == self.MODULE and f.rule == ".date()"]
        assert planted, (
            "the scanner did not report a deliberately planted `.date()` in "
            f"{self.MODULE}, so it could not report a real one either — the "
            "clean assertion in the caller would be vacuous"
        )

"""The settlement gate must wait for the STATION-LOCAL day to end.

`factory.py` opened the gate on `datetime.now(UTC).date()`:

    today = datetime.now(UTC).date()
    ...
    if td >= today:
        continue  # observation window not closed

That is the UTC civil day. Kalshi weather contracts settle on the OBSERVING
STATION's local civil day — `station_tz.py` says so in its own docstring, and
warns that "a caller that cannot resolve a timezone must not aggregate a day at
all". The gate therefore opened by each station's own UTC offset — 4h for the
Eastern cities under EDT, 5h for Central under CDT, 7h for Pacific under PDT, 7h
year-round for Phoenix. The measured per-series confirmation lives in
`station_tz.local_day_has_closed`'s docstring and is deliberately not restated
here, because the same five numbers copied into four files are five numbers that
will drift.

`_local_day_features` then aggregated a TRUNCATED day, and `_settle` wrote the
outcome with no completeness check. Truncation can only shrink an observed range
and a precipitation SUM, so a late-evening storm records as not-having-happened —
and the wrong value lands in `alpha_event_ledger.realized_value`, which is the
CRPS ground truth a correct model is then scored against. That write is
irreversible, which is why this is the first thing fixed.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from sibyl.domains.weather.station_tz import local_day_has_closed


class TestTheNamedIncident:
    def test_denver_at_0005Z_has_not_closed_its_local_day(self):
        """The audit's named input, verbatim.

        Settle sweep at 2026-08-15T00:05Z for target_date 2026-08-14, city DEN.
        UTC has rolled over, so the old gate opened. The clock at KDEN reads
        2026-08-14 18:05 MDT — five hours and fifty-five minutes of the
        settlement day still to come. A 19:30 MDT thunderstorm would contribute
        0 to precipitation_in and settle the contract NO, permanently.
        """
        now = datetime(2026, 8, 15, 0, 5, tzinfo=UTC)
        assert local_day_has_closed("DEN", date(2026, 8, 14), now=now) is False

    def test_the_old_utc_rule_would_have_said_yes(self):
        """Pins the DIFFERENCE, so this test cannot pass by agreeing with the bug."""
        now = datetime(2026, 8, 15, 0, 5, tzinfo=UTC)
        assert date(2026, 8, 14) < now.date(), "the old gate's condition held here"
        assert local_day_has_closed("DEN", date(2026, 8, 14), now=now) is False


class TestItClosesWhenTheLocalDayActuallyEnds:
    def test_denver_after_local_midnight_plus_margin(self):
        # 2026-08-15 00:00 MDT == 06:00Z. With the default margin the gate opens
        # after that, not before.
        now = datetime(2026, 8, 15, 7, 30, tzinfo=UTC)
        assert local_day_has_closed("DEN", date(2026, 8, 14), now=now) is True

    def test_exactly_at_local_midnight_is_not_yet_open(self):
        """The last hourly METAR of a local day is typically :53 and is published
        after it. Opening exactly at local midnight races that observation."""
        now = datetime(2026, 8, 15, 6, 0, tzinfo=UTC)  # 00:00 MDT
        assert local_day_has_closed("DEN", date(2026, 8, 14), now=now) is False


class TestZonesDisagreeAndThatIsThePoint:
    @pytest.mark.parametrize(
        ("city", "closed"),
        [
            ("NYC", True),  # 04:00Z rollover under EDT — closed by 05:00Z
            ("CHI", False),  # 05:00Z — not yet
            ("DEN", False),  # 06:00Z
            ("LAX", False),  # 07:00Z
            ("PHX", False),  # 07:00Z year-round, no DST
        ],
    )
    def test_one_instant_gives_different_answers_per_city(self, city, closed):
        """05:30Z on 2026-08-15 is past midnight in New York and not in Phoenix.

        A single UTC rule cannot express this, which is the whole defect.
        """
        now = datetime(2026, 8, 15, 5, 30, tzinfo=UTC)
        assert local_day_has_closed(city, date(2026, 8, 14), now=now) is closed


class TestDST:
    def test_spring_forward_day_is_23_hours(self):
        """2026-03-08 is the US spring-forward. The local day is 23h long, so it
        ends an hour EARLIER in UTC than a normal March day would."""
        # 2026-03-09 00:00 EDT == 04:00Z (post-transition offset)
        assert (
            local_day_has_closed(
                "NYC", date(2026, 3, 8), now=datetime(2026, 3, 9, 3, 30, tzinfo=UTC)
            )
            is False
        )
        assert (
            local_day_has_closed(
                "NYC", date(2026, 3, 8), now=datetime(2026, 3, 9, 5, 30, tzinfo=UTC)
            )
            is True
        )

    def test_fall_back_day_is_25_hours(self):
        """2026-11-01 is the US fall-back; the local day is 25h long and ends an
        hour LATER in UTC. A fixed-offset table gets this wrong twice a year."""
        # 2026-11-02 00:00 EST == 05:00Z
        assert (
            local_day_has_closed(
                "NYC", date(2026, 11, 1), now=datetime(2026, 11, 2, 4, 30, tzinfo=UTC)
            )
            is False
        )
        assert (
            local_day_has_closed(
                "NYC", date(2026, 11, 1), now=datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
            )
            is True
        )

    def test_phoenix_does_not_shift(self):
        """America/Phoenix ignores DST, so its boundary is 07:00Z all year — the
        one city where a 'US Mountain' offset assumption breaks in summer."""
        for d, nxt in (
            (date(2026, 1, 14), date(2026, 1, 15)),
            (date(2026, 7, 14), date(2026, 7, 15)),
        ):
            assert (
                local_day_has_closed(
                    "PHX", d, now=datetime(nxt.year, nxt.month, nxt.day, 6, 30, tzinfo=UTC)
                )
                is False
            )
            assert (
                local_day_has_closed(
                    "PHX", d, now=datetime(nxt.year, nxt.month, nxt.day, 8, 30, tzinfo=UTC)
                )
                is True
            )


class TestFailClosed:
    def test_an_unknown_city_returns_None_not_False(self):
        """None and False are different claims. False says "the day is still
        running"; None says "I cannot tell you". `station_tz` already refuses to
        guess a timezone, and a caller must not settle on either — but it must be
        able to tell an unresolvable station from a live one when it logs why."""
        out = local_day_has_closed("XXX", date(2026, 8, 14), now=datetime(2026, 8, 20, tzinfo=UTC))
        assert out is None

    def test_a_naive_now_is_refused(self):
        """A naive timestamp has no basis, and guessing one is how this whole
        class of defect starts."""
        with pytest.raises(ValueError):
            local_day_has_closed("DEN", date(2026, 8, 14), now=datetime(2026, 8, 15, 0, 5))


class TestTheGateItselfIsExercised:
    """Drive `_settle`, not just the predicate it calls.

    Two earlier versions of this class were VACUOUS and mutation testing caught
    both. First it tested `local_day_has_closed` alone, so reverting the wired
    gate left all 1,461 tests green. Then it asserted `settle(...) == []`, which
    is ALSO true when the gate opens and the NWS fetch simply fails offline —
    the assertion could not tell "blocked" from "attempted and died".

    The observable that separates them is whether the fetcher is reached at all:
    a closed gate short-circuits before any network work. `NWSFetcher` is
    imported INSIDE `_make_weather_settler`, so patching the module attribute
    before the factory runs is what the spy binds to.
    """

    @staticmethod
    def _spied_settler(monkeypatch, now):
        """The real settler, clock pinned, with the fetcher replaced by a spy."""
        import sibyl.cli.factory as fac
        from sibyl.domains.weather.data import nws_fetcher as nws

        calls: list[tuple] = []

        class _SpyFetcher:
            def __init__(self, *a, **k):
                calls.append(("construct", a, k))

            def __getattr__(self, name):
                def _rec(*a, **k):
                    calls.append((name, a, k))
                    raise AssertionError(
                        f"the gate let {name} through — the local day had not closed"
                    )

                return _rec

        monkeypatch.setattr(nws, "NWSFetcher", _SpyFetcher)
        return fac._make_weather_settler(now_fn=lambda: now), calls

    def test_a_contract_whose_local_day_is_still_running_never_reaches_the_fetcher(
        self, monkeypatch
    ):
        """The audit's named input, driven through the real settler.

        DEN / 2026-08-14 at 2026-08-15T00:05Z. UTC has rolled over — the old gate
        opened here — while KDEN reads 18:05 MDT with 5h55m of the settlement day
        left. Settling now writes an irreversible wrong `realized_value`.

        Asserting on the SPY, not on the return value: an empty return is also
        what a failed fetch produces, so it cannot pin the gate.
        """
        from datetime import UTC, datetime

        settle, calls = self._spied_settler(monkeypatch, datetime(2026, 8, 15, 0, 5, tzinfo=UTC))
        out = settle(["KXHIGH-26AUG14-DEN-T50"])

        assert calls == [], (
            "the settler reached the observation fetcher while KDEN's local day "
            f"was still running — gate did not hold. calls={calls}"
        )
        assert out == []

    def test_a_closed_local_day_DOES_reach_the_fetcher(self, monkeypatch):
        """The other direction. Without this, a gate that blocks EVERYTHING would
        pass the test above — permanently silent settlement is its own defect."""
        from datetime import UTC, datetime

        settle, calls = self._spied_settler(monkeypatch, datetime(2026, 8, 16, 12, 0, tzinfo=UTC))
        try:
            settle(["KXHIGH-26AUG14-DEN-T50"])
        except AssertionError:
            pass  # the spy raises once reached; reaching it is the assertion
        assert calls, "a fully-closed local day must be allowed through to settle"

    # A previous version of this file claimed the gate's None branch was
    # UNREACHABLE, on the grounds that `city not in CITY_STATIONS` short-circuits
    # first and `test_fetcher.py::test_every_station_has_a_timezone` pins that a
    # station cannot ship without a zone. That was WRONG, and the panel round of
    # 2026-09-11 caught it: `CITY_STATIONS` membership and zone RESOLUTION are
    # different things. `city_timezone` has a second None path —
    # `except ZoneInfoNotFoundError` — which fires for a fully-registered city on
    # a host whose tzdata is missing or stripped, which is the exact host the
    # branch exists for. `TestTheNoneBranchIsReachable` below drives it.


class TestOneSweepSplitsTwoCities:
    """The test that no UTC derivation can pass, however it is written.

    Every test above this one can, in principle, be satisfied by a gate that is
    still UTC-based and merely SHIFTED — add seven hours to the old rule and
    Denver's named incident passes while New York silently waits too long. What
    no single-offset rule can do is give two cities DIFFERENT answers about the
    SAME target date at the SAME instant.

    2026-08-15T05:30Z is 01:30 EDT on the 15th (New York's 2026-08-14 ended at
    04:00Z and the margin expired at 05:00Z) and 23:30 MDT on the 14th (Denver's
    day has 30 minutes left). The old gate reduced both sides to a civil date and
    could not express that; it settled both. The fix must settle exactly one.

    The observable is which (city, target_date) pairs reach `fetch_observation`,
    because a settler that is merely OFFLINE also returns `[]`.
    """

    @staticmethod
    def _recording_settler(monkeypatch, now):
        """Real settler, clock pinned, fetcher recording rather than raising.

        Distinct from `TestTheGateItselfIsExercised._spied_settler`: that spy
        raises on first contact, which is the right shape for "nothing at all
        must get through" but cannot report WHICH of several cities did. This one
        records and returns `None`, so `_settle` skips the observation and the
        recorded pairs are the whole answer.
        """
        import sibyl.cli.factory as fac
        from sibyl.domains.weather.data import nws_fetcher as nws

        fetched: list[tuple[str, str]] = []

        class _RecordingFetcher:
            async def fetch_observation(self, city, target_date):
                fetched.append((city, target_date))
                return None

            async def close(self):
                return None

        monkeypatch.setattr(nws, "NWSFetcher", _RecordingFetcher)
        return fac._make_weather_settler(now_fn=lambda: now), fetched

    def test_new_york_settles_and_denver_waits_at_the_same_instant(self, monkeypatch):
        settle, fetched = self._recording_settler(
            monkeypatch, datetime(2026, 8, 15, 5, 30, tzinfo=UTC)
        )
        out = settle(
            [
                "KXHIGH-26AUG14-NYC-T80",
                "KXHIGH-26AUG14-DEN-T50",
            ]
        )

        assert fetched == [("NYC", "2026-08-14")], (
            "at 05:30Z New York's 2026-08-14 has closed and Denver's has not. "
            f"Any rule that answers both alike is the defect. fetched={fetched}"
        )
        assert out == []
        # A MIXED book is the only one that reaches the FINAL return with a
        # non-empty `pending` — the single-contract pending tests below all exit
        # through `if not grouped`. Three panel legs independently named the same
        # green mutation: drop `pending=pending` from that final return and every
        # other test stays green while every real sweep that settles anything
        # silently spends its still-running days as dead-letter misses. This
        # assertion is what makes that mutation red.
        #
        # BOTH cities are pending now, for DIFFERENT reasons, and the fetch
        # assertion above is what still tells them apart. Denver's local day is
        # still running, so the settler never asks about it. New York's has
        # closed and was fetched — it is pending because the settler takes its
        # outcome from the venue's determination and this sweep has none, which
        # at 05:30Z on the following day is well inside the wait window. The
        # split this class is named for lives in `fetched`, not in `pending`.
        assert out.pending == frozenset({"KXHIGH-26AUG14-DEN-T50", "KXHIGH-26AUG14-NYC-T80"})

    def test_the_old_utc_rule_would_have_settled_both(self):
        """Pins that the discriminating instant really does discriminate.

        Without this, the test above could be passing because the contract ids
        differ rather than because the boundary does — and the assertion it makes
        about the OLD rule would be an unchecked claim in a docstring.
        """
        now = datetime(2026, 8, 15, 5, 30, tzinfo=UTC)
        td = date(2026, 8, 14)
        assert td < now.date(), "the old `td >= datetime.now(UTC).date()` gate opened here"
        assert local_day_has_closed("NYC", td, now=now) is True
        assert local_day_has_closed("DEN", td, now=now) is False


class TestAgreesWithCivilDayHasClosed:
    """ADR-029's twin, pinned.

    ADR-029 R3 routes a weather station's settlement day to `station_tz.py` and
    says the row is deliberately NOT a `Basis` member — a station's zone is data,
    `Basis` is a closed set of rules whose member count a test pins. So
    `civil.day_has_closed` cannot be handed `America/Phoenix` and this helper is
    the zone-parameterised twin of it.

    A twin that is never compared drifts. Where the two CAN be compared — a
    station whose zone is a `Basis` zone — they must agree, margin included. If
    someone later changes `civil.day_bounds`'s boundary convention (`>=` to `>`,
    or the day-start offset), this fails instead of leaving weather quietly on
    the old convention.
    """

    @pytest.mark.parametrize("margin_minutes", [0, 60, 180])
    @pytest.mark.parametrize(
        "instant",
        [
            datetime(2026, 8, 15, 3, 59, tzinfo=UTC),
            datetime(2026, 8, 15, 4, 0, tzinfo=UTC),
            datetime(2026, 8, 15, 5, 0, tzinfo=UTC),
            datetime(2026, 8, 15, 7, 30, tzinfo=UTC),
            # Fall-back: NYC's 2026-11-01 is 25h and ends 05:00Z, not 04:00Z.
            datetime(2026, 11, 2, 4, 30, tzinfo=UTC),
            datetime(2026, 11, 2, 6, 30, tzinfo=UTC),
        ],
    )
    def test_nyc_matches_basis_kalshi_et(self, instant, margin_minutes):
        from datetime import timedelta

        from sibyl.civil import Basis, day_has_closed

        day = date(2026, 11, 1) if instant.month == 11 else date(2026, 8, 14)
        assert Basis.KALSHI_ET.zone.key == "America/New_York", (
            "this test only means something while the two zones are the same one"
        )
        assert local_day_has_closed(
            "NYC", day, now=instant, margin_minutes=margin_minutes
        ) is day_has_closed(
            day, Basis.KALSHI_ET, now=instant, margin=timedelta(minutes=margin_minutes)
        )


class TestTheDefaultMarginIsPinnedToTheMinute:
    """Measured: without this the default was only pinned within (30, 90].

    Panel round 2026-09-11. Mutating `LOCAL_DAY_CLOSE_MARGIN_MINUTES` to 45 or to
    90 left all 36 tests green; only 20/30 (too small, caught by CHI at 05:30Z)
    and 120 (too large) failed. 45 is the direction that matters — it moves the
    gate 15 minutes TOWARD the :53 METAR race the margin exists to avoid, which
    is the irreversible-wrong-write direction, and every other test in this file
    sits far enough from a boundary not to notice.

    So pin it to the minute, from BOTH sides, on a non-Eastern city — and pin it
    through the DEFAULT, because `TestAgreesWithCivilDayHasClosed` passes
    `margin_minutes` explicitly and therefore never reads the constant at all.
    """

    # DEN's 2026-08-14 ends at 2026-08-15 00:00 MDT == 06:00Z.
    DEN_CLOSES_AT = datetime(2026, 8, 15, 6, 0, tzinfo=UTC)

    def test_one_minute_before_the_default_margin_is_not_open(self):
        from datetime import timedelta

        from sibyl.domains.weather.station_tz import LOCAL_DAY_CLOSE_MARGIN_MINUTES

        now = self.DEN_CLOSES_AT + timedelta(minutes=LOCAL_DAY_CLOSE_MARGIN_MINUTES - 1)
        assert local_day_has_closed("DEN", date(2026, 8, 14), now=now) is False

    def test_exactly_at_the_default_margin_is_open(self):
        from datetime import timedelta

        from sibyl.domains.weather.station_tz import LOCAL_DAY_CLOSE_MARGIN_MINUTES

        now = self.DEN_CLOSES_AT + timedelta(minutes=LOCAL_DAY_CLOSE_MARGIN_MINUTES)
        assert local_day_has_closed("DEN", date(2026, 8, 14), now=now) is True

    def test_the_default_is_sixty_minutes(self):
        """The two tests above pin the RELATION to whatever the constant says.
        This pins the constant, so shortening it is a visible decision."""
        from sibyl.domains.weather.station_tz import LOCAL_DAY_CLOSE_MARGIN_MINUTES

        assert LOCAL_DAY_CLOSE_MARGIN_MINUTES == 60


class TestDSTBeyondTheEasternCities:
    """`TestDST` covers NYC and PHX only. Chicago and Los Angeles shift too.

    Not hypothetical coverage: an implementation that resolved NYC through tzdata
    and every other city through a fixed offset would pass every other test in
    this file. Both fall-back days below are 25 hours, so a fixed-offset table is
    an hour wrong on each.
    """

    @pytest.mark.parametrize(
        ("city", "before_z", "after_z"),
        [
            # 2026-11-01 fall-back. CHI ends 2026-11-02 00:00 CST == 06:00Z
            # (05:00Z under CDT); margin pushes the open to 07:00Z.
            (
                "CHI",
                datetime(2026, 11, 2, 6, 30, tzinfo=UTC),
                datetime(2026, 11, 2, 7, 30, tzinfo=UTC),
            ),
            # LAX ends 2026-11-02 00:00 PST == 08:00Z (07:00Z under PDT);
            # margin pushes the open to 09:00Z.
            (
                "LAX",
                datetime(2026, 11, 2, 8, 30, tzinfo=UTC),
                datetime(2026, 11, 2, 9, 30, tzinfo=UTC),
            ),
        ],
    )
    def test_fall_back_day_is_25_hours_west_of_eastern(self, city, before_z, after_z):
        assert local_day_has_closed(city, date(2026, 11, 1), now=before_z) is False
        assert local_day_has_closed(city, date(2026, 11, 1), now=after_z) is True


class TestTheNaiveGuardRejectsAFakeOffset:
    """The `utcoffset() is None` half of the guard was unpinned — measured.

    Deleting `or now.tzinfo.utcoffset(now) is None` left all 36 tests green,
    because the only naive test passes `tzinfo=None`. A tzinfo that answers None
    is naive in every way that matters; without the second clause it reaches the
    comparison and raises `TypeError` from deep inside instead of the message
    that says what is wrong. This matches `civil.civil_day`'s guard exactly.
    """

    def test_a_tzinfo_that_answers_no_offset_is_refused(self):
        from datetime import tzinfo as _tzinfo

        class _NoOffset(_tzinfo):
            def utcoffset(self, dt):
                return None

            def dst(self, dt):
                return None

            def tzname(self, dt):
                return "NOPE"

        with pytest.raises(ValueError, match="tz-aware"):
            local_day_has_closed(
                "DEN", date(2026, 8, 14), now=datetime(2026, 8, 15, 0, 5, tzinfo=_NoOffset())
            )


class TestTheNoneBranchIsReachable:
    """A live, fully-registered city whose zone stops resolving.

    `city_timezone` returns None on TWO paths: an unknown city, and
    `ZoneInfoNotFoundError` for a known one on a host without tzdata. Only the
    first is filtered by `city not in CITY_STATIONS`; the second reaches the gate
    with a real city, which is why the gate has a None branch at all.

    Measured 2026-09-11: deleting that branch entirely — letting `if not closed`
    absorb None — left all 895 weather + settler tests green. It is deleted-as-
    dead-code waiting to happen, so drive it.
    """

    @staticmethod
    def _settler_with_unresolvable_zone(monkeypatch, now):
        import sibyl.cli.factory as fac
        from sibyl.domains.weather import station_tz
        from sibyl.domains.weather.data import nws_fetcher as nws

        fetched: list[tuple[str, str]] = []

        class _RecordingFetcher:
            async def fetch_observation(self, city, target_date):
                fetched.append((city, target_date))
                return None

            async def close(self):
                return None

        monkeypatch.setattr(nws, "NWSFetcher", _RecordingFetcher)
        # The tzdata-missing shape: a real CITY_STATIONS city whose zone cannot
        # be constructed. Patched on the module the gate imports it from.
        monkeypatch.setattr(station_tz, "city_timezone", lambda city: None)
        return fac._make_weather_settler(now_fn=lambda: now), fetched

    def test_it_declines_loudly_and_never_reaches_the_fetcher(self, monkeypatch, caplog):
        import logging

        settle, fetched = self._settler_with_unresolvable_zone(
            monkeypatch, datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            out = settle(["KXHIGH-26AUG14-DEN-T50", "KXHIGH-26AUG14-DEN-T60"])

        assert fetched == [], "a station with no resolvable zone must not be aggregated"
        assert list(out) == []
        warnings = [r for r in caplog.records if "no station timezone" in r.getMessage()]
        assert len(warnings) == 1, (
            "one line per (city, target_date) per sweep, not per contract — two "
            f"strikes of one city-day must not log twice. got {len(warnings)}"
        )

    def test_two_different_city_days_get_two_warnings(self, monkeypatch, caplog):
        """The dedup key is (city, target_date), and that is the claim under test.

        Both legs of the test above share one city-day, so narrowing the key to
        `(city,)` would leave them green while collapsing every date a broken
        city has open into a single line — a pure log-suppression mutation the
        suite would otherwise bless.
        """
        import logging

        settle, _ = self._settler_with_unresolvable_zone(
            monkeypatch, datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            settle(["KXHIGH-26AUG14-DEN-T50", "KXHIGH-26AUG15-DEN-T50"])
        warnings = [r for r in caplog.records if "no station timezone" in r.getMessage()]
        assert len(warnings) == 2, f"one line per city-DAY, not per city. got {len(warnings)}"

    def test_the_dedup_is_per_sweep_not_per_process(self, monkeypatch, caplog):
        """`warned_unresolvable` is rebuilt inside `_settle`, so a second sweep
        warns again. Hoisting it to factory scope would mute every sweep after
        the first — the silencing direction, and green without this test."""
        import logging

        settle, _ = self._settler_with_unresolvable_zone(
            monkeypatch, datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        )
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            settle(["KXHIGH-26AUG14-DEN-T50"])
            first = len([r for r in caplog.records if "no station timezone" in r.getMessage()])
            settle(["KXHIGH-26AUG14-DEN-T50"])
            second = len([r for r in caplog.records if "no station timezone" in r.getMessage()])
        assert (first, second) == (1, 2), (
            "the second sweep must warn again — a broken zone that logs once per "
            f"process is invisible by the time anyone looks. got {(first, second)}"
        )

    def test_an_unresolvable_zone_is_NOT_reported_pending(self, monkeypatch):
        """None is not False. A day that is still running will resolve itself and
        must be named PENDING; a broken instrument will not, and naming it pending
        would keep it in the sweep forever with nothing to fix it."""
        settle, _ = self._settler_with_unresolvable_zone(
            monkeypatch, datetime(2026, 8, 20, 12, 0, tzinfo=UTC)
        )
        out = settle(["KXHIGH-26AUG14-DEN-T50"])
        assert getattr(out, "pending", frozenset()) == frozenset()


class TestAnOpenDayIsPENDINGNotAMiss:
    """The declines this gate adds must not be spent as dead-letter misses.

    `live_trader._sweep_forecast_domain` dead-letters a contract the settler
    leaves unresolved for `_FORECAST_DEAD_LETTER_MISSES` (3) CONSECUTIVE sweeps —
    "excluded from settler calls until restart" — and
    `open_forecast_rows_for_domain` returns EVERY open row rather than a window
    near expiry, so a contract whose target date is still ahead is unresolvable
    for hours while `paper_weather.toml`'s `poll_interval_seconds = 300.0` burns
    three sweeps in fifteen minutes.

    That hazard predates this PR, but this PR makes every weather contract wait
    |station offset| + 60 min LONGER than the UTC gate did, so the gate must say
    which declines are "not yet" rather than "cannot". `SettlementBatch.pending`
    is the existing mechanism (PR #2162 added it for exactly this, after the Fed
    settler's refusals were being spent as misses: "'settled wrong' had become
    'never settled'").
    """

    def test_a_still_running_local_day_is_reported_pending(self, monkeypatch):
        import sibyl.cli.factory as fac
        from sibyl.domains.weather.data import nws_fetcher as nws

        class _NeverCalled:
            def __getattr__(self, name):
                raise AssertionError(f"gate let {name} through")

        monkeypatch.setattr(nws, "NWSFetcher", _NeverCalled)
        settle = fac._make_weather_settler(now_fn=lambda: datetime(2026, 8, 15, 0, 5, tzinfo=UTC))
        out = settle(["KXHIGH-26AUG14-DEN-T50"])

        assert list(out) == []
        assert out.pending == frozenset({"KXHIGH-26AUG14-DEN-T50"}), (
            "a day that is merely still running must be PENDING; a plain list "
            "spends it as one of the three misses that dead-letter the contract"
        )

    def test_a_closed_day_is_not_pending(self, monkeypatch):
        """The other direction: `pending` must not swallow everything, or the
        dead-letter guard stops working for genuinely unresolvable ids.

        The db handle is supplied and returns NO ROWS, which is the whole point: it
        means "the venue has not ruled", not "we could not ask". Constructing the
        settler without one would make `venue_verdicts` report a LOOKUP FAILURE, and a
        failed lookup pends everything by design — we have learned nothing, including
        whether we have waited long enough to give up. Passing no handle here would
        therefore exercise the opposite branch and assert the opposite thing.
        """
        import sibyl.cli.factory as fac
        from sibyl.domains.weather.data import nws_fetcher as nws

        class _RecordingFetcher:
            async def fetch_observation(self, city, target_date):
                return None

            async def close(self):
                return None

        class _NoVerdicts:
            def fetch_all_dicts(self, query, params=None):
                return []

        monkeypatch.setattr(nws, "NWSFetcher", _RecordingFetcher)
        # One microsecond past VENUE_SETTLEMENT_BOUND (10 days after 08-15T00:00Z). Up to
        # the bound a missing verdict is still pending (#2395; it was 24h).
        settle = fac._make_weather_settler(
            _NoVerdicts(), now_fn=lambda: datetime(2026, 8, 25, 0, 0, 0, 1, tzinfo=UTC)
        )
        out = settle(["KXHIGH-26AUG14-DEN-T50"])
        assert out.pending == frozenset()

    def test_the_composed_settler_carries_weather_pending_through(self, monkeypatch):
        """`_compose_settlers` unions each settler's pending; without that the
        weather batch's pending would be dropped on a multi-domain book, which is
        where this actually runs."""
        import sibyl.cli.factory as fac
        from sibyl.domains.weather.data import nws_fetcher as nws

        class _NeverCalled:
            def __getattr__(self, name):
                raise AssertionError(f"gate let {name} through")

        monkeypatch.setattr(nws, "NWSFetcher", _NeverCalled)
        weather = fac._make_weather_settler(now_fn=lambda: datetime(2026, 8, 15, 0, 5, tzinfo=UTC))
        composed = fac._compose_settlers([weather, lambda ids: []])
        out = composed({"KXHIGH-26AUG14-DEN-T50"})
        assert out.pending == frozenset({"KXHIGH-26AUG14-DEN-T50"})

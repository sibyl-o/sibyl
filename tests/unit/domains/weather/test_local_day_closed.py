"""The settlement gate must wait for the STATION-LOCAL day to end.

`factory.py` opened the gate on `datetime.now(UTC).date()`:

    today = datetime.now(UTC).date()
    ...
    if td >= today:
        continue  # observation window not closed

That is the UTC civil day. Kalshi weather contracts settle on the OBSERVING
STATION's local civil day — `station_tz.py` says so in its own docstring, and
warns that "a caller that cannot resolve a timezone must not aggregate a day at
all". The gate therefore opened |station offset| hours EARLY: 4h for the Eastern
cities under EDT, 6h for Central, 7h for Pacific, and 7h year-round for Phoenix.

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

    # An unresolvable-timezone case is deliberately NOT tested at the gate: the
    # pre-existing `city not in CITY_STATIONS` check short-circuits first, and
    # `test_fetcher.py::test_every_station_has_a_timezone` pins that a station
    # cannot ship without a zone. The None branch is therefore unreachable HERE,
    # and its semantics are covered at the helper level by
    # `TestFailClosed::test_an_unknown_city_returns_None_not_False`. Writing a
    # gate-level test for a state the gate cannot enter would pin a fiction.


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

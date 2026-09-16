"""A date-addressed market must not be scored with a week-addressed guess.

Kalshi lists an NFL game as ``KXNFLGAME-{YY}{MON}{DD}-{AWAY}{HOME}-{TEAM}`` — the
market's address is a **civil date**. The NFL plugin's features are addressed by
``(season, week)`` *and* by the team vocabulary the trainer used. The live path
bridged both with guesses: ``week or 1``, and the ticker's own spelling.

Nothing sets that week. There is no live caller of ``set_week``/``set_context``
(only ``backtest.py`` and a docstring), and ``configs/paper_nfl.toml``'s
``[domains.nfl]`` block carries only ``enabled`` and ``model_dir``. So
``_current_week`` is ``None`` and the literal ``1`` reached the extractor for
every live prediction, making the Elo cut ``season = S AND week < 1`` select
**zero** current-season games.

Measured on gmk 2026-09-07, last 24h of ``sibyl-paper-nfl``: 20 distinct Week-2
contracts (Sep 17/20/21) scored and at least 10 with orders placed, while Week 1
had not been played. It was already producing orders.

**Every named input below is a Week-2 date.** A Week-1 ``as_of`` passes against
the buggy code too — ``week or 1`` *is* 1 in Week 1 — so a Week-1 test would be
vacuous by construction. For the same reason the fix produces no observable
change for Week-1 contracts: resolution returns week 1 and the Elo cut still
selects nothing. Do not read Week-1 output as evidence either way.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import numpy as np
import pytest

from sibyl.civil import Basis
from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.season_week import (
    _BASIS,
    _EXACT_SQL,
    _WINDOW_SQL,
    ScheduleAddress,
    Unresolved,
    _as_date,
    nfl_season_for,
    resolve_season_week,
)
from sibyl.domains.nfl.teams import _TO_DB

# From the live journal, 2026-09-07: a Week-2 game the book placed orders on
# while Week 1 was still unplayed. Blob "CINHOU" with team CIN -> away CIN, home HOU.
WEEK2_CONTRACT = "KXNFLGAME-26SEP20CINHOU-CIN"
WEEK2_DATE = "2026-09-20"
WEEK2_DAY = dt.date(2026, 9, 20)

# The franchises Kalshi and nflverse spell differently: (ticker code, `games` code).
# Written out deliberately — see `test_the_map_still_covers_every_known_divergence`.
_KNOWN_DIVERGENCES = [("LAR", "LA"), ("JAC", "JAX"), ("WSH", "WAS")]


def _meta(**extra: Any) -> ContractMetadata:
    base: dict[str, Any] = {
        "team": "CIN",
        "home_team": "HOU",
        "away_team": "CIN",
        "season": 2026,
        "game_date": WEEK2_DATE,
        "is_home": False,
    }
    base.update(extra)
    return ContractMetadata(
        domain="nfl", contract_type="moneyline", raw_id=WEEK2_CONTRACT, extra=base
    )


class _RecordingExtractor:
    """Records the (home, away, season, week) the model actually extracts on."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int, Any]] = []

    def extract(self, home: str, away: str, season: int, week: Any) -> dict[str, float]:
        self.calls.append((home, away, season, week))
        return {"f0": 0.0}


def _rows(*specs: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    """Schedule rows in the real column order: season, week, home_team, away_team."""
    return list(specs)


def _model(rows: Any) -> tuple[NFLPredictionModel, _RecordingExtractor]:
    """A loaded model whose schedule lookup returns `rows`.

    `rows` may be a list, an Exception to raise, or a callable(sql, params).
    """
    db = MagicMock()
    if isinstance(rows, Exception) or callable(rows):
        db.fetch_all.side_effect = rows
    else:
        db.fetch_all.return_value = rows
    m = NFLPredictionModel(db=db)
    m._loaded = True
    ex = _RecordingExtractor()
    m._feature_extractor = ex
    m._feature_names = ["f0"]

    win = MagicMock()
    win.predict_proba.return_value = np.array([[0.4, 0.6]])
    m._win_prob_model = win
    spread = MagicMock()
    spread.predict.return_value = np.array([-3.0])
    m._spread_model = spread
    total = MagicMock()
    total.predict.return_value = np.array([44.0])
    m._total_model = total
    return m, ex


class TestTheNamedInput:
    """2026-09-20 is Week 2. The model must not extract Week-1 features for it."""

    def test_a_week_two_contract_is_extracted_on_week_two(self):
        m, ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta())
        assert ex.calls, "the extractor was never reached"
        _home, _away, season, week = ex.calls[0]
        assert (season, week) == (2026, 2), (
            f"scored on (season={season}, week={week}); the schedule says Week 2. "
            "`week or 1` reaches this assertion as week=1."
        )

    def test_the_lookup_takes_the_ET_civil_day_of_the_kickoff(self):
        """A 20:20 ET kickoff is the NEXT day in UTC — 55 of 272 ingested 2026
        games differ. Taking ``::date`` on the raw stamp would move every
        Sunday-night and Monday-night game off its own slate."""
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta())
        sql = m._db.fetch_all.call_args[0][0]
        assert "AT TIME ZONE 'America/New_York'" in sql, sql
        assert "kickoff::date" not in sql, "raw ::date on a timestamptz is the UTC day"

    def test_the_bound_date_is_a_date_object_not_a_string(self):
        """Panel review: bound as a tz-aware datetime, or cast with ``%s::date``,
        the comparand resolves in the SESSION timezone — UTC on this deployment —
        silently reproducing the defect for exactly the evening games it fixes.
        Normalizing in Python keeps the basis out of the session."""
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta())
        params = m._db.fetch_all.call_args[0][1]
        assert isinstance(params[2], dt.date) and not isinstance(params[2], dt.datetime)
        assert params[2] == dt.date(2026, 9, 20)

    def test_a_datetime_game_date_is_reduced_in_ET_like_the_statement_is(self):
        """Panel round 2: the earlier form of this test used 20:20 **UTC**, which
        is still Sep 20 in ET, so it could not tell an ET reduction from a UTC one
        — green was evidence of nothing. This instant is a 20:20 **ET** kickoff:
        Sep 20 in ET, Sep 21 in UTC. A bare ``.date()`` on the aware datetime
        binds Sep 21 and the game resolves, if at all, only through the reschedule
        window — the same one-day error as ``kickoff::date``, committed in Python.
        """
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(
            WEEK2_CONTRACT,
            _meta(game_date=dt.datetime(2026, 9, 21, 0, 20, tzinfo=dt.UTC)),
        )
        params = m._db.fetch_all.call_args[0][1]
        assert isinstance(params[2], dt.date) and not isinstance(params[2], dt.datetime)
        assert params[2] == dt.date(2026, 9, 20), (
            f"bound {params[2]}; that instant is 2026-09-20 20:20 in America/New_York, "
            "which is the civil day the statement compares against"
        )

    def test_the_reduction_names_EASTERN_and_not_merely_some_US_zone(self):
        """Panel round 3: both ET cases used evening kickoffs, which share a civil
        day with Central and Pacific, so ``_ET = ZoneInfo("America/Chicago")``
        survived them. The statement names ``America/New_York`` specifically.
        00:30 ET is the 21st in Eastern and still the 20th in Central.
        """
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(
            WEEK2_CONTRACT,
            _meta(game_date=dt.datetime(2026, 9, 21, 4, 30, tzinfo=dt.UTC)),
        )
        assert m._db.fetch_all.call_args[0][1][2] == dt.date(2026, 9, 21), (
            "that instant is 2026-09-21 00:30 in America/New_York and 2026-09-20 "
            "23:30 in America/Chicago — the statement names New York"
        )

    def test_a_naive_datetime_keeps_its_own_civil_day(self):
        """No instant to place, so there is no zone to place it in.

        Panel round 3 noted this cannot, on its own, discriminate the
        ``tzinfo is not None`` guard from its absence: ``.astimezone()`` on a naive
        value assumes the SYSTEM zone, so the answer would depend on the machine.
        Asserting equality with ``value.date()`` is the machine-independent form of
        the invariant — the fields the caller supplied, whatever zone the host is
        in.
        """
        naive = dt.datetime(2026, 9, 20, 20, 20)
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta(game_date=naive))
        assert m._db.fetch_all.call_args[0][1][2] == naive.date() == dt.date(2026, 9, 20)


class TestTheBasisIsNamedOnce:
    """ADR-029: the Python half and the SQL half must name the SAME calendar.

    The module routes every reduction through ``civil_day(value, _BASIS)``, while
    the statements carry a hardcoded zone literal — they cannot interpolate
    ``_BASIS.zone.key``, because ``scripts/check_civil_day_basis.py`` reads string
    LITERALS and an f-string would split ``(kickoff AT TIME ZONE `` away from
    ``)::date``, making the compliant zoned form read to the gate as a bare
    session-timezone cast. That is the seam these tests close: two spellings of one
    calendar, with nothing structural holding them together.
    """

    def test_the_sql_comparand_is_the_whole_zoned_cast_not_merely_a_zone_mention(self):
        """A mutation that retimes either half alone goes red here.

        The existing ET tests check each half separately — one greps the SQL, one
        asserts the bound day — so a mutation that moved BOTH halves to Chicago
        together would keep them consistent and this assertion would still hold,
        which is correct: that mutation is a change of basis, not a drift. What
        this catches is the asymmetric one.

        Panel round 4 (Kimi): asserting the zone SUBSTRING was not enough. This
        comparand mentions the right zone, keeps ``kickoff::date`` absent, and is
        accepted by ``scripts/check_civil_day_basis.py`` — its ``_operand_before``
        finds a balanced group with a zone in it — yet re-introduces exactly the
        session dependence this module exists to remove::

            ((kickoff AT TIME ZONE 'America/New_York') AT TIME ZONE 'UTC')::date

        The outer conversion hands the cast a ``timestamptz`` again, so ``::date``
        resolves in the SESSION zone. It is value-identical under the UTC session
        the integration lane pins, which is why that lane cannot see it either
        (``TestTheBasisSurvivesRealSql`` now also runs at a non-UTC session). The
        shape, not the substring, is the invariant.
        """
        for sql in (_EXACT_SQL, _WINDOW_SQL):
            assert f"(kickoff AT TIME ZONE '{_BASIS.zone.key}')::date" in sql, (
                f"the comparand is not the whole zoned cast; _BASIS is {_BASIS.name} "
                f"({_BASIS.zone.key}) and the statement is {sql}"
            )

    def test_the_basis_is_the_eastern_contract_day_and_starts_at_midnight(self):
        """``Basis`` members are identity-compared, so swapping ``_BASIS`` for
        another Eastern-zoned member (``NYSE_SESSION``) or for a member whose day
        opens the previous evening (``CME_TRADE_DATE``, 17:00 CT) both go red —
        the second because a Sunday-evening kickoff would land on Monday.
        """
        assert _BASIS is Basis.KALSHI_ET
        assert _BASIS.value.day_start == dt.timedelta(0)

    def test_a_naive_datetime_keeps_its_fields_under_the_named_basis(self):
        """The naive branch states the zone rather than passing the value through:
        ``civil_day`` REFUSES a naive instant. Stating ``_BASIS.zone`` and reducing
        under ``_BASIS`` returns the caller's own fields, which is what the old
        bare ``.date()`` did — with the calendar named instead of inherited.
        """
        for naive in (
            dt.datetime(2026, 9, 20, 20, 20),
            dt.datetime(2026, 9, 20, 0, 0),
            dt.datetime(2026, 9, 20, 23, 59, 59),
            dt.datetime(2026, 11, 1, 1, 30, fold=1),  # ambiguous ET local time
            dt.datetime(2026, 3, 8, 2, 30),  # nonexistent ET local time
        ):
            assert _as_date(naive) == naive.date(), naive

    def test_an_aware_datetime_reduces_to_the_eastern_day_not_its_own(self):
        """The instant an ET reduction and an own-zone reduction disagree about.

        2026-09-21 00:20 UTC is 2026-09-20 20:20 in New York. ``value.date()`` on
        the value as given answers the 21st; the statement compares against the
        20th. Both directions are covered: the Pacific case is the mirror, where
        the Eastern day is the LATER one.
        """
        utc_evening = dt.datetime(2026, 9, 21, 0, 20, tzinfo=dt.UTC)
        assert utc_evening.date() == dt.date(2026, 9, 21), "premise"
        assert _as_date(utc_evening) == dt.date(2026, 9, 20)

        pacific_late = dt.datetime(2026, 9, 19, 21, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        assert pacific_late.date() == dt.date(2026, 9, 19), "premise"
        assert _as_date(pacific_late) == dt.date(2026, 9, 20), (
            "2026-09-19 21:30 Pacific is 2026-09-20 00:30 Eastern; reducing in the "
            "value's own zone answers the 19th"
        )

    def test_as_date_absorbs_the_contracts_refusal_instead_of_propagating_it(self):
        """``civil_day`` refuses a naive instant; ``_as_date`` must not.

        Panel round 4 (Grok, DeepSeek, Kimi): the first version of this test called
        ``civil_day`` directly, so it pinned ``sibyl.civil`` rather than this
        module's wrapper — the refusal is exactly what ``_as_date`` is responsible
        for absorbing, by STATING a zone. Driving the wrapper is the assertion that
        matters, and ``resolve_season_week`` documents that it never raises.
        """
        from sibyl.civil import civil_day

        naive = dt.datetime(2026, 9, 20, 20, 20)
        with pytest.raises(ValueError, match="needs an aware instant"):
            civil_day(naive, _BASIS)  # the premise: the contract does refuse
        assert _as_date(naive) == dt.date(2026, 9, 20)  # the wrapper does not

    def test_a_tzinfo_that_reports_no_offset_is_naive_and_is_not_refused(self):
        """Panel round 4 — the datetime for which the OLD and NEW derivations differ.

        Python calls a value NAIVE when ``utcoffset()`` returns ``None``, even with
        a ``tzinfo`` attached. Guarding on ``tzinfo is not None`` therefore sent
        such a value down the aware branch, where the OLD code let ``astimezone``
        assume the HOST zone — ET in production, UTC in CI, i.e. a different answer
        per machine — and where ``civil_day`` raises outright. Neither is right:
        ``_as_date`` is called OUTSIDE the ``_query`` try/except, so a raise would
        escape ``resolve_season_week``, which documents that it never raises.

        Guarding on the offset puts the value on the naive arm, which answers its
        written fields on every host. 00:30 is chosen deliberately: under the old
        host-dependent path a UTC host answers the PREVIOUS day.
        """

        class _NoOffset(dt.tzinfo):
            def utcoffset(self, value):
                return None

            def dst(self, value):
                return None

            def tzname(self, value):
                return None

        for wall in (
            dt.datetime(2026, 9, 20, 0, 30),
            dt.datetime(2026, 9, 20, 20, 20),
            dt.datetime(2026, 9, 20, 23, 59),
        ):
            pseudo = wall.replace(tzinfo=_NoOffset())
            assert pseudo.tzinfo is not None, "premise: a tzinfo IS attached"
            assert pseudo.utcoffset() is None, "premise: yet Python calls it naive"
            assert _as_date(pseudo) == wall.date(), (
                f"{pseudo!r} must answer its written day on every host, like any other naive value"
            )

    def test_both_branches_pass_the_module_basis_to_the_contract(self, monkeypatch):
        """Panel round 4 (OpenAI, Kimi, Grok): the mutation the other tests miss.

        ``civil_day(value, Basis.NYSE_SESSION)`` at a call site, with ``_BASIS``
        left as ``KALSHI_ET``, changes no value — ``NYSE_SESSION`` is ``_Rule(_ET)``
        with the same ``day_start`` — so every value assertion, the identity
        assertion and the SQL coupling all stay green while the "one basis, named
        once" contract is broken. Only observing the argument catches it, and it
        must be observed on BOTH arms: a split basis is the drift that matters.

        ``_as_date`` looks ``civil_day`` up in the module globals at call time, so
        patching the module attribute interposes on both arms. ``monkeypatch``
        rather than a hand-rolled ``try/finally`` (panel round 5): a leaked spy
        here delegates to the real function, so it would poison later tests
        INVISIBLY rather than failing them.
        """
        import sibyl.domains.nfl.season_week as mod

        seen: list[Any] = []
        real = mod.civil_day

        def _spy(instant, basis):
            seen.append(basis)
            return real(instant, basis)

        monkeypatch.setattr(mod, "civil_day", _spy)
        assert _as_date(dt.datetime(2026, 9, 21, 0, 20, tzinfo=dt.UTC)) == dt.date(2026, 9, 20)
        assert _as_date(dt.datetime(2026, 9, 20, 20, 20)) == dt.date(2026, 9, 20)

        assert len(seen) == 2, f"expected the aware and naive arms to reduce once each; got {seen}"
        for basis in seen:
            assert basis is _BASIS, (
                f"a reduction named {getattr(basis, 'name', basis)} while the module's "
                f"basis is {_BASIS.name}; equal-valued members are still different calendars"
            )

    def test_a_misbehaving_tzinfo_is_refused_not_raised(self):
        """Panel round 5, unanimous: the new guard CALLS caller-supplied code.

        ``tzinfo is not None`` was an attribute read and could not raise.
        ``utcoffset()`` executes the caller's method, and ``datetime`` validates
        what it returns, so four distinct escapes exist where there were none at
        the guard itself. ``_as_date`` runs OUTSIDE ``_query``'s try/except, so
        each one propagated out of ``resolve_season_week``, which documents that
        it never raises.

        This is not a regression the basis work introduced — the pre-contract body
        reached ``astimezone`` and raised on the same inputs — but the comment
        added in round 4 claimed the hole was closed, so now it is. A datetime
        whose zone cannot be interrogated is an unusable game date, which is
        exactly what ``NO_DATE`` means.
        """

        class _Raises(dt.tzinfo):
            def utcoffset(self, value):
                raise RuntimeError("boom from caller code")

        class _WrongType(dt.tzinfo):
            def utcoffset(self, value):
                return "UTC"  # datetime raises TypeError on a non-timedelta

        class _OutOfRange(dt.tzinfo):
            def utcoffset(self, value):
                return dt.timedelta(hours=25)  # datetime raises ValueError

        broken = [
            dt.datetime(2026, 9, 20, 20, 20, tzinfo=_Raises()),
            dt.datetime(2026, 9, 20, 20, 20, tzinfo=_WrongType()),
            dt.datetime(2026, 9, 20, 20, 20, tzinfo=_OutOfRange()),
            dt.datetime.min.replace(tzinfo=dt.UTC),  # astimezone underflows
        ]
        db = MagicMock()
        db.fetch_all.return_value = []
        for value in broken:
            assert _as_date(value) is None, f"{value!r} must answer None, not raise"
            assert (
                resolve_season_week(db, home_team="HOU", away_team="CIN", game_date=value)
                is Unresolved.NO_DATE
            ), f"{value!r} escaped the caller's never-raises contract"
        db.fetch_all.assert_not_called()

    def test_the_refusal_says_which_value_and_which_failure(self, caplog):
        """Panel round 6: the handler's diagnostic is its only output, so a test
        that reads return values only leaves deleting the log a free mutation.

        The message must also not blame the tzinfo, because one input in the case
        above has a perfectly good one: ``datetime.min`` in UTC fails on
        ``astimezone`` OVERFLOW, not on an uninterrogable zone. Six of six legs
        called the original wording misleading for exactly that value, which was
        sitting in this file's own battery.
        """
        with caplog.at_level(logging.WARNING, logger="sibyl.domains.nfl.season_week"):
            assert _as_date(dt.datetime.min.replace(tzinfo=dt.UTC)) is None
        assert caplog.records, "the refusal was silent"
        message = caplog.records[-1].getMessage()
        assert "OverflowError" in message, (
            f"the message names no failure, so an operator cannot tell an unusable "
            f"zone from an out-of-range instant: {message!r}"
        )
        # Not a bare "tzinfo" search: the value's own repr contains `tzinfo=utc`,
        # which is the message quoting the input rather than blaming it.
        assert "unusable tzinfo" not in message, (
            f"UTC is a perfectly usable tzinfo here; the message blames it: {message!r}"
        )

    def test_a_date_at_the_edge_of_the_calendar_refuses_instead_of_overflowing(self):
        """Panel round 6 (GLM, Kimi, DeepSeek): the last measured escape.

        ``_as_date`` hands a ``date`` straight back, so ``date.max`` never reaches
        the datetime arm's handler — and the caller then computes
        ``day + timedelta(days=_RESCHEDULE_WINDOW_DAYS)``, which raises
        ``OverflowError`` out of a function documented to never raise. Deferring it
        would have left that docstring false, which is the same shape of defect —
        an overclaiming comment — that rounds 4 and 5 were spent correcting.

        The clamps bind only outside any representable NFL schedule, so no real
        lookup changes; ``date.max`` simply searches a window that stops at the end
        of the calendar instead of running off it.
        """
        db = MagicMock()
        db.fetch_all.return_value = []
        for edge in (dt.date.max, dt.date.min, dt.datetime.max.replace(tzinfo=dt.UTC)):
            out = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date=edge)
            assert isinstance(out, Unresolved), f"{edge!r} did not resolve to a reason: {out!r}"


class TestRefusesRatherThanGuessing:
    """The precedent is in this file already: 6,265 opponent-less predictions were
    minted because an unscoreable contract was answered instead of refused."""

    def test_an_unresolvable_game_refuses_and_never_extracts(self):
        m, ex = _model([])
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["confidence"] == 0.0 and out["probability"] == 0.5
        assert ex.calls == [], "features were extracted for a game the schedule cannot place"

    def test_an_ambiguous_schedule_refuses(self):
        m, ex = _model(_rows((2026, 2, "HOU", "CIN"), (2026, 3, "HOU", "CIN")))
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["refusal_reason"] == Unresolved.AMBIGUOUS.value
        assert ex.calls == []

    def test_a_missing_game_date_refuses(self):
        m, ex = _model(_rows((2026, 2, "HOU", "CIN")))
        meta = _meta()
        meta.extra.pop("game_date")
        out = m.predict_full(WEEK2_CONTRACT, meta)
        assert out["refusal_reason"] == Unresolved.NO_DATE.value
        assert ex.calls == []

    def test_no_database_refuses(self):
        m, ex = _model(None)
        m._db = None
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["refusal_reason"] == Unresolved.NO_DB.value
        assert ex.calls == []


class TestARefusalMustSayWhy:
    """Panel review, 7 of 7 legs: ``{"probability": 0.5, "confidence": 0.0}`` is
    the exact shape ``monitoring/feature_starvation.py`` detects. A schedule miss
    and a starved feature vector then become indistinguishable, and they have
    opposite runbooks. Worse, a database outage would read as "this contract is
    unscoreable" — a claim about the contract rather than about the database.
    """

    def test_every_reason_is_distinct_and_reaches_the_caller(self):
        cases = [
            ([], Unresolved.NOT_ON_SCHEDULE),
            (_rows((2026, 2, "HOU", "CIN"), (2026, 3, "HOU", "CIN")), Unresolved.AMBIGUOUS),
            (RuntimeError("pg down"), Unresolved.DB_ERROR),
        ]
        seen = set()
        for rows, expected in cases:
            m, _ex = _model(rows)
            out = m.predict_full(WEEK2_CONTRACT, _meta())
            assert out["refusal_reason"] == expected.value, expected
            seen.add(out["refusal_reason"])
        assert len(seen) == len(cases), "reasons collapsed into one another"

    def test_a_database_outage_is_not_reported_as_an_unscoreable_contract(self):
        m, ex = _model(RuntimeError("connection reset"))
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["refusal_reason"] == Unresolved.DB_ERROR.value
        assert out["refusal_reason"] != Unresolved.NOT_ON_SCHEDULE.value
        assert ex.calls == []

    def test_an_opponentless_contract_is_not_reported_as_a_missing_date(self):
        """Panel round 2. The legacy ``KXNFL-{YY}-WIN-{TEAM}`` season shape carries
        ``away_team=""`` and no date, and resolution runs BEFORE the opponent
        guard, so it used to refuse with ``no_date``. Two faults sharing one name
        is the exact failure this enum exists to prevent: "the date did not parse"
        sends the operator at the ticker grammar, while "this contract has no
        opponent" is a shape fact no date would fix.
        """
        m, ex = _model(_rows((2026, 2, "HOU", "CIN")))
        meta = ContractMetadata(
            domain="nfl",
            contract_type="win",
            raw_id="KXNFL-26-WIN-HOU",
            extra={"team": "HOU", "home_team": "HOU", "away_team": "", "season": 2026},
        )
        out = m.predict_full("KXNFL-26-WIN-HOU", meta)
        assert out["refusal_reason"] == Unresolved.NO_MATCHUP.value
        assert out["refusal_reason"] != Unresolved.NO_DATE.value
        assert ex.calls == []
        m._db.fetch_all.assert_not_called()

    def test_a_dated_contract_missing_only_its_opponent_still_says_no_matchup(self):
        """The discriminating case: a date IS present, so `no_date` would be
        flatly false rather than merely unhelpful."""
        got = resolve_season_week(MagicMock(), home_team="HOU", away_team="", game_date=WEEK2_DATE)
        assert got is Unresolved.NO_MATCHUP

    def test_the_missing_date_refusal_is_logged(self, caplog):
        """It used to return on a bare guard with no log at all, so the most
        common refusal would have been invisible even in journald."""
        with caplog.at_level(logging.WARNING, logger="sibyl.domains.nfl.season_week"):
            got = resolve_season_week(
                MagicMock(), home_team="HOU", away_team="CIN", game_date="not-a-date"
            )
        assert got is Unresolved.NO_DATE
        assert any("no usable game date" in r.getMessage() for r in caplog.records)


class TestTheScheduleMovesAndTheTickerDoesNot:
    """Panel review: exact-date equality permanently refuses a rescheduled game.
    Flex scheduling starts Week 5 and moves games across civil days with 28 days'
    notice; postponements move them too. ``games.kickoff`` follows, the minted
    ticker does not. An exact match is tried first and a bounded window only as a
    fallback, and the window must still resolve to exactly one game."""

    def test_a_game_flexed_to_another_day_still_resolves(self):
        seen: list[str] = []

        def answer(sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
            seen.append(sql)
            return _rows((2026, 5, "HOU", "CIN")) if "BETWEEN" in sql else []

        m, ex = _model(answer)
        m.predict_full(WEEK2_CONTRACT, _meta())
        assert ex.calls and ex.calls[0][3] == 5
        assert len(seen) == 2, "the exact-day query must be tried before the window"
        assert "BETWEEN" not in seen[0], "the exact-day query must come first"

    def test_the_exact_day_wins_when_it_matches(self):
        m, ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta())
        assert m._db.fetch_all.call_count == 1, "no window query when the day matches"
        assert ex.calls[0][3] == 2

    def test_the_window_is_narrower_than_two_meetings_of_one_pair(self):
        """Division rivals play twice a season. The window must never be wide
        enough to span both, or it creates the ambiguity it exists to survive."""
        from sibyl.domains.nfl.season_week import _RESCHEDULE_WINDOW_DAYS

        # The window is TWO-SIDED, so the span it admits is 2*W+1 civil days, not
        # W. Asserting `W < 7` passed for 6 — a 13-day span that can reach a
        # rematch in the adjacent week and manufacture the ambiguity the window
        # exists to survive. Pin the span, which is the property the docstring
        # actually claims.
        assert 2 * _RESCHEDULE_WINDOW_DAYS + 1 <= 7, (
            f"window spans {2 * _RESCHEDULE_WINDOW_DAYS + 1} civil days; two meetings "
            "of one pair can be as close as consecutive weeks"
        )

    def test_the_bound_window_is_the_constant_the_span_test_pins(self):
        """Panel round 6, found by the mutation battery rather than a leg.

        The test above pins the CONSTANT. Extracting ``_reschedule_window`` to hold
        the calendar clamps put a second place where the span is written, and
        widening it there to 4 days left the whole suite green — the constant test
        cannot see a helper that stopped consulting the constant. Asserting the
        BOUND parameters closes the seam the refactor opened.
        """
        from sibyl.domains.nfl.season_week import _RESCHEDULE_WINDOW_DAYS

        def answer(sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
            return _rows((2026, 5, "HOU", "CIN")) if "BETWEEN" in sql else []

        m, _ex = _model(answer)
        m.predict_full(WEEK2_CONTRACT, _meta())
        window_call = [c for c in m._db.fetch_all.call_args_list if "BETWEEN" in c[0][0]]
        assert window_call, "the window query was never issued"
        _home, _away, lo, hi = window_call[0][0][1]
        span = dt.timedelta(days=_RESCHEDULE_WINDOW_DAYS)
        assert (lo, hi) == (WEEK2_DAY - span, WEEK2_DAY + span), (
            f"bound window {lo}..{hi}; the constant says {WEEK2_DAY - span}..{WEEK2_DAY + span}"
        )


class TestOrientationIsRefusedNotInverted:
    """Kalshi and nflverse can disagree on the designated home team for a
    neutral-site or international game. Adopting the reversal silently would
    invert home-field terms and the probability side, since ``is_home`` comes from
    the ticker — noise that looks like signal, which the direction rule ranks
    below an honest refusal."""

    def test_a_reversed_matchup_refuses_with_its_own_reason(self):
        def answer(sql: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
            # only the reversed pair exists on the schedule
            return _rows((2026, 2, "CIN", "HOU")) if params[0] == "CIN" else []

        m, ex = _model(answer)
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["refusal_reason"] == Unresolved.ORIENTATION_MISMATCH.value
        assert ex.calls == [], "a reversed match must never be scored"


class TestTheTeamVocabularyMustMatchTraining:
    """Panel review found this, and it is a live wrong number rather than a style
    point.

    ``trainer.py`` selects ``home_team, away_team`` FROM ``games`` and passes those
    strings straight into ``NFLFeatureExtractor.extract``, so the trained
    vocabulary is the DB form — LA, JAX, WAS. The ticker carries LAR, JAC, WSH,
    nothing in the feature path normalizes, and ``EloRatings`` is keyed by whatever
    string it is handed. Those three franchises were served a rating that was
    never stored.

    An earlier version of this file asserted the OPPOSITE — that the extractor
    should keep receiving the ticker spelling — with a confident rationale. That
    assertion was wrong and would have pinned the defect as intended behaviour.
    """

    def test_the_extractor_receives_the_schedules_spelling_not_the_tickers(self):
        m, ex = _model(_rows((2026, 2, "LA", "SF")))
        m.predict_full(
            "KXNFLGAME-26SEP10SFLAR-LAR",
            _meta(home_team="LAR", away_team="SF", game_date="2026-09-10"),
        )
        assert ex.calls, "the extractor was never reached"
        home, away, _season, _week = ex.calls[0]
        assert home == "LA", (
            f"extracted on {home!r}; the trainer extracted on 'LA', so EloRatings "
            "has no entry under 'LAR' and this franchise scores off a default"
        )
        assert away == "SF"

    def test_the_query_uses_the_schedules_spelling_too(self):
        m, _ex = _model(_rows((2026, 2, "JAX", "CLE")))
        m.predict_full(
            "KXNFLGAME-26SEP13CLEJAC-CLE",
            _meta(home_team="JAC", away_team="CLE", game_date="2026-09-13"),
        )
        assert m._db.fetch_all.call_args[0][1][0] == "JAX"

    def test_a_team_needing_no_mapping_is_unchanged(self):
        m, ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta())
        assert ex.calls[0][0] == "HOU" and ex.calls[0][1] == "CIN"

    def test_the_map_still_covers_every_known_divergence(self):
        """The cases below are written out rather than read from ``_TO_DB``,
        because a parametrization driven by the map cannot see a DELETION from it
        — the case would vanish with the entry and the suite would stay green,
        which is precisely the mutation panel round 2 found survives. This
        assertion is the other half: the map may GAIN entries freely (the next
        test insists each new one be covered), but it may not quietly lose one.
        """
        for ticker_code, db_code in _KNOWN_DIVERGENCES:
            assert _TO_DB.get(ticker_code) == db_code, (
                f"{ticker_code} no longer maps to {db_code}; `games` holds {db_code}, so "
                f"that franchise's contracts would query a spelling no row carries"
            )

    def test_no_mapping_is_added_without_a_case_below(self):
        assert set(_TO_DB) == {t for t, _ in _KNOWN_DIVERGENCES}, (
            "a new ticker->DB mapping was added; add it to _KNOWN_DIVERGENCES so it "
            "is exercised end to end rather than trusted"
        )

    @pytest.mark.parametrize("side", ["home", "away"])
    @pytest.mark.parametrize(("ticker_code", "db_code"), _KNOWN_DIVERGENCES)
    def test_every_mapped_franchise_reaches_the_extractor_in_the_db_spelling(
        self, ticker_code: str, db_code: str, side: str
    ):
        """Panel round 2: two of the three mapped franchises were pinned and WSH
        was pinned nowhere, so deleting ``"WSH": "WAS"`` from ``_TO_DB`` left the
        whole suite green while taking the Commanders' book dark.

        Panel round 3 found the same blind spot one axis over: every case put the
        diverging code on the HOME side, so deleting the away half of the
        normalization was a surviving mutation. Orientation is parametrized now —
        a franchise is no less dark for being the visitor.
        """
        home, away = (ticker_code, "CIN") if side == "home" else ("CIN", ticker_code)
        row_home, row_away = (db_code, "CIN") if side == "home" else ("CIN", db_code)
        idx = 0 if side == "home" else 1

        m, ex = _model(_rows((2026, 2, row_home, row_away)))
        m.predict_full(
            f"KXNFLGAME-26SEP20{away}{home}-{away}",
            _meta(home_team=home, away_team=away),
        )
        bound = m._db.fetch_all.call_args[0][1][idx]
        assert bound == db_code, (
            f"queried on {bound!r}; `games` holds {db_code!r}, so the ticker's "
            f"{ticker_code!r} matches no row and the book goes dark"
        )
        assert ex.calls, "the extractor was never reached"
        assert ex.calls[0][idx] == db_code, (
            f"extracted on {ex.calls[0][idx]!r}; the trainer extracted on {db_code!r}, so "
            "EloRatings has no entry under the ticker spelling"
        )

    @pytest.mark.parametrize("side", ["home", "away"])
    @pytest.mark.parametrize(("ticker_code", "db_code"), _KNOWN_DIVERGENCES)
    def test_a_caller_supplied_week_does_not_route_around_the_vocabulary(
        self, ticker_code: str, db_code: str, side: str
    ):
        """The schedule adoption lives inside ``if week is None``, so before the
        normalization was hoisted, any caller passing BOTH a week and a ticker
        spelling fed the untrained string straight to ``EloRatings`` — the fixed
        defect through a side door. Both sides, for the round-3 reason above."""
        home, away = (ticker_code, "CIN") if side == "home" else ("CIN", ticker_code)
        idx = 0 if side == "home" else 1

        m, ex = _model(None)
        m.predict_full(
            f"KXNFLGAME-26SEP20{away}{home}-{away}",
            _meta(home_team=home, away_team=away),
            week=5,
        )
        m._db.fetch_all.assert_not_called()
        assert ex.calls[0][idx] == db_code


class TestTheSeasonComesFromTheDateNotTheCalendarYear:
    def test_a_january_playoff_contract_uses_the_prior_seasons_number(self):
        """`parser.py` sets season to the CALENDAR year and its month map includes
        JAN, so a 2027-01-10 playoff game claims season 2027 while `games` keys it
        under 2026."""
        m, ex = _model(_rows((2026, 19, "HOU", "CIN")))
        m.predict_full(
            "KXNFLGAME-27JAN10CINHOU-CIN",
            _meta(season=2027, game_date="2027-01-10"),
        )
        assert ex.calls, "the extractor was never reached"
        _h, _a, season, week = ex.calls[0]
        assert season == 2026, f"extracted on season {season}; the schedule says 2026"
        assert week == 19

    def test_the_season_is_corrected_even_when_a_week_is_supplied(self):
        """A supplied week skips resolution, so a season correction that lived
        inside that branch would never reach a caller that passes one.

        Panel round 2 corrected the rationale this docstring used to give: it named
        `backtest.py` as the victim, and the source says otherwise — that caller's
        metadata carries no `game_date` (so the correction is a no-op for it) and
        its season comes from the `games` row rather than from a parsed ticker, and
        it selects `game_type = 'REG'` only, so it evaluates no postseason row at
        all. The invariant worth pinning is the general one: parser-derived extras
        plus an explicit week must still land on the schedule's season.
        """
        m, ex = _model(None)
        m.predict_full(
            "KXNFLGAME-27JAN10CINHOU-CIN",
            _meta(season=2027, game_date="2027-01-10"),
            week=19,
        )
        assert ex.calls[0][2] == 2026, "the calendar year survived into a backtest row"
        m._db.fetch_all.assert_not_called()

    def test_the_rule_matches_the_one_nfl_props_already_states(self):
        assert nfl_season_for("2027-01-10", default=0) == 2026
        assert nfl_season_for("2027-02-08", default=0) == 2026  # Super Bowl
        assert nfl_season_for("2026-09-20", default=0) == 2026
        assert nfl_season_for(None, default=1999) == 1999


class TestAnExplicitWeekIsStillHonored:
    def test_a_caller_supplied_week_does_not_query_the_schedule(self):
        m, ex = _model(None)
        m.predict_full(WEEK2_CONTRACT, _meta(), week=7)
        assert ex.calls[0][3] == 7
        m._db.fetch_all.assert_not_called()


class TestDuplicateRowsAreNotAmbiguity:
    def test_the_query_selects_distinct_addresses(self):
        """The schema constrains only ``game_id``, so a replayed ingestion can
        leave two identical rows. Identical rows are not a conflict, and refusing
        them would take the book dark on an operational hiccup."""
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(WEEK2_CONTRACT, _meta())
        assert "SELECT DISTINCT" in m._db.fetch_all.call_args[0][0]


class TestShapesWithAnOpponentButNoDate:
    """`_SPREAD_PATTERN` and `_TOTAL_PATTERN` set a real ``away_team`` but no
    ``game_date`` — only the dated ``KXNFLGAME-`` branch sets one. Those contracts
    refuse now, where before they were scored with week-1 features.

    Deliberate, and recorded so it stays deliberate. Measured on gmk over 72h: the
    book scored 541,890 `KXNFLGAME-` lines and 50 `KXNFL-` lines, all of the latter
    `-WIN-` season futures, which refuse for a different reason again
    (`no_matchup`) because they carry no opponent. No spread or total contract is
    live, so this path is dormant.
    """

    def _spread_meta(self) -> ContractMetadata:
        return ContractMetadata(
            domain="nfl",
            contract_type="spread",
            raw_id="KXNFL-26-SPREAD-KC-BAL--3.0",
            extra={"home_team": "KC", "away_team": "BAL", "season": 2026, "line": -3.0},
        )

    def test_a_spread_shape_without_a_game_date_refuses(self):
        m, ex = _model(_rows((2026, 2, "KC", "BAL")))
        out = m.predict_full("KXNFL-26-SPREAD-KC-BAL--3.0", self._spread_meta())
        assert out["refusal_reason"] == Unresolved.NO_DATE.value
        assert ex.calls == []
        m._db.fetch_all.assert_not_called()

    def test_the_same_shape_scores_when_a_week_is_supplied(self):
        m, ex = _model(None)
        m.predict_full("KXNFL-26-SPREAD-KC-BAL--3.0", self._spread_meta(), week=5)
        assert ex.calls and ex.calls[0][3] == 5


class TestTheResolverContractDirectly:
    def test_a_resolved_address_carries_how_it_was_found(self):
        db = MagicMock()
        db.fetch_all.return_value = _rows((2026, 2, "HOU", "CIN"))
        got = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date=WEEK2_DATE)
        assert isinstance(got, ScheduleAddress)
        assert (got.season, got.week, got.resolved_by) == (2026, 2, "exact_day")

    def test_a_null_week_row_is_not_on_the_schedule(self):
        db = MagicMock()
        db.fetch_all.return_value = [(2026, None, "HOU", "CIN")]
        got = resolve_season_week(db, home_team="HOU", away_team="CIN", game_date=WEEK2_DATE)
        assert got is Unresolved.NOT_ON_SCHEDULE


class TestTheStatementItselfCarriesInvariantsAMockCannotSee:
    """A ``MagicMock`` returns canned rows regardless of the SQL, so every
    assertion above passes for ANY statement text. Mutation testing proved that
    concretely: changing ``LIMIT 2`` to ``LIMIT 1``, swapping ``home_team`` and
    ``away_team`` in the WHERE clause, and swapping the ``season``/``week``
    columns in the SELECT list ALL left this suite green while breaking the query
    in production.

    So the statement's own structure is asserted here. Each of these is a real
    failure mode, not a change-detector:

    * ``LIMIT 2`` — with ``LIMIT 1`` a duplicate can never be observed, so the
      ambiguity refusal above becomes unreachable and the first arbitrary row is
      silently accepted.
    * ``home_team`` bound before ``away_team`` — the parameters are passed in that
      order, so reversing the clause matches nothing and takes the whole book dark
      with no test failing.
    * the SELECT column order — the row is unpacked positionally, so swapping
      ``season`` and ``week`` assigns each the other's value.

    ``tests/integration/test_season_week_sql.py`` executes the statement against a
    real PostgreSQL and is the authoritative check; this class is the fast one.
    """

    def _statements(self) -> list[str]:
        from sibyl.domains.nfl.season_week import _EXACT_SQL, _WINDOW_SQL

        return [_EXACT_SQL, _WINDOW_SQL]

    def test_limit_two_so_a_second_row_is_observable(self):
        for sql in self._statements():
            assert "LIMIT 2" in sql, "LIMIT 1 makes the ambiguity refusal unreachable"

    def test_home_is_bound_before_away(self):
        for sql in self._statements():
            assert sql.index("home_team = %s") < sql.index("away_team = %s"), (
                "params are passed (home, away); reversing the clause matches nothing"
            )

    def test_the_select_list_matches_the_positional_unpacking(self):
        for sql in self._statements():
            select = sql.split("FROM")[0]
            assert select.index("season") < select.index("week") < select.index("home_team")
            assert select.index("home_team") < select.index("away_team")

    def test_the_zone_conversion_precedes_the_cast(self):
        """``(kickoff AT TIME ZONE 'zone')::date`` is correct;
        ``kickoff::date AT TIME ZONE 'zone'`` applies the zone after the instant
        has already been discarded."""
        for sql in self._statements():
            assert "(kickoff AT TIME ZONE 'America/New_York')::date" in sql
            assert "kickoff::date" not in sql

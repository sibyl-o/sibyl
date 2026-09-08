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

import numpy as np

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.season_week import (
    ScheduleAddress,
    Unresolved,
    nfl_season_for,
    resolve_season_week,
)

# From the live journal, 2026-09-07: a Week-2 game the book placed orders on
# while Week 1 was still unplayed. Blob "CINHOU" with team CIN -> away CIN, home HOU.
WEEK2_CONTRACT = "KXNFLGAME-26SEP20CINHOU-CIN"
WEEK2_DATE = "2026-09-20"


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

    def test_a_datetime_game_date_is_normalized_rather_than_bound_raw(self):
        m, _ex = _model(_rows((2026, 2, "HOU", "CIN")))
        m.predict_full(
            WEEK2_CONTRACT,
            _meta(game_date=dt.datetime(2026, 9, 20, 20, 20, tzinfo=dt.UTC)),
        )
        params = m._db.fetch_all.call_args[0][1]
        assert params[2] == dt.date(2026, 9, 20)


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

        assert _RESCHEDULE_WINDOW_DAYS < 7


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
        """Panel review: the backtester supplies a week, so it skipped resolution
        entirely and kept the parser's calendar-year season for every postseason
        row it evaluated. The correction is now unconditional."""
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
    `-WIN-` season futures that already refused on the missing-opponent guard. No
    spread or total contract is live, so this path is dormant.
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

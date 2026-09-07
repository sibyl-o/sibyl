"""A date-addressed market must not be scored with a week-addressed guess.

Kalshi lists an NFL game as ``KXNFLGAME-{YY}{MON}{DD}-{AWAY}{HOME}-{TEAM}`` — the
market's address is a **civil date**. Every one of the 434 NFL features is
addressed by ``(season, week)``. The live path bridged the two with ``week or 1``.

Nothing sets that week. There is no live caller of ``set_week``/``set_context``
(only ``backtest.py`` and a docstring), and ``configs/paper_nfl.toml``'s
``[domains.nfl]`` block carries only ``enabled`` and ``model_dir``. So
``_current_week`` is ``None`` and the literal ``1`` reached the extractor for
every live prediction. The Elo point-in-time cut is
``season = %s AND week < %s``, which at week 1 selects **zero** games from the
current season — every rating, rolling form, rest and situational feature frozen
at the prior season's end.

Measured on gmk 2026-09-07, last 24h of ``sibyl-paper-nfl``: 20 distinct Week-2
contracts (Sep 17/20/21) scored and at least 10 with orders placed, while Week 1
had not yet been played. So this is not a defect that begins when Week 2 starts —
it was already producing orders.

**Every named input below is a Week-2 date.** A Week-1 ``as_of`` passes against
the buggy code too — ``week or 1`` *is* 1 in Week 1 — so a Week-1 test would be
vacuous by construction.

The second defect in the same seam: ``parser.py`` sets ``season`` to the
CALENDAR year, and ``_MONTH_MAP`` includes JAN/FEB. A January playoff contract
therefore claims a season one greater than the one ``games`` keys it under.
``nfl_props/parser.py::_nfl_season`` already carries the correct rule and says
in its own docstring that there should be ONE definition; the moneyline parser
never used it. Resolving both fields from the schedule fixes both defects with
one lookup.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import numpy as np

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.model import NFLPredictionModel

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
    """Records the (season, week) the model actually extracts on."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, int, Any]] = []

    def extract(self, home: str, away: str, season: int, week: Any) -> dict[str, float]:
        self.calls.append((home, away, season, week))
        return {"f0": 0.0}


def _model(rows: list[tuple[Any, ...]] | None) -> tuple[NFLPredictionModel, _RecordingExtractor]:
    """A loaded model whose schedule lookup returns `rows`, with a recording extractor."""
    db = MagicMock()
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
        m, ex = _model([(2026, 2)])
        m.predict_full(WEEK2_CONTRACT, _meta())
        assert ex.calls, "the extractor was never reached"
        _home, _away, season, week = ex.calls[0]
        assert (season, week) == (2026, 2), (
            f"scored on (season={season}, week={week}); the schedule says Week 2. "
            "`week or 1` reaches this assertion as week=1."
        )

    def test_the_lookup_takes_the_ET_civil_day_of_the_kickoff(self):
        """A 20:20 ET kickoff is the NEXT day in UTC. Taking ``::date`` on the raw
        stamp would move every Sunday-night and Monday-night game off its own
        slate — the basis defect this whole change exists to remove."""
        m, _ex = _model([(2026, 2)])
        m.predict_full(WEEK2_CONTRACT, _meta())
        sql = m._db.fetch_all.call_args[0][0]
        assert "AT TIME ZONE 'America/New_York'" in sql, sql
        assert "kickoff::date" not in sql, "raw ::date on a timestamptz is the UTC day"


class TestRefusesRatherThanGuessing:
    """The precedent is in this file already: 6,265 opponent-less predictions were
    minted because an unscoreable contract was answered instead of refused."""

    def test_an_unresolvable_game_refuses_and_never_extracts(self):
        m, ex = _model([])
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["confidence"] == 0.0 and out["probability"] == 0.5
        assert ex.calls == [], "features were extracted for a game the schedule cannot place"

    def test_an_ambiguous_schedule_refuses(self):
        """Two rows for one (home, away, date) means the schedule cannot identify
        the game. Picking the first would be a guess wearing a lookup's clothes."""
        m, ex = _model([(2026, 2), (2026, 3)])
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["confidence"] == 0.0
        assert ex.calls == []

    def test_a_missing_game_date_refuses(self):
        m, ex = _model([(2026, 2)])
        meta = _meta()
        meta.extra.pop("game_date")
        out = m.predict_full(WEEK2_CONTRACT, meta)
        assert out["confidence"] == 0.0
        assert ex.calls == []

    def test_no_database_refuses(self):
        m, ex = _model(None)
        m._db = None
        out = m.predict_full(WEEK2_CONTRACT, _meta())
        assert out["confidence"] == 0.0
        assert ex.calls == []


class TestTheSeasonComesFromTheScheduleNotTheCalendarYear:
    def test_a_january_playoff_contract_uses_the_prior_seasons_number(self):
        """`parser.py` sets season to the CALENDAR year and _MONTH_MAP includes JAN,
        so a 2027-01-10 playoff game claims season 2027 while `games` keys it under
        2026. The schedule is authoritative for both fields."""
        m, ex = _model([(2026, 19)])
        m.predict_full(
            "KXNFLGAME-27JAN10CINHOU-CIN",
            _meta(season=2027, game_date="2027-01-10"),
        )
        assert ex.calls, "the extractor was never reached"
        _h, _a, season, week = ex.calls[0]
        assert season == 2026, f"extracted on season {season}; the schedule says 2026"
        assert week == 19


class TestAnExplicitWeekIsStillHonored:
    def test_a_caller_supplied_week_does_not_query_the_schedule(self):
        """The backtester passes (season, week) directly. That path must not start
        depending on a live schedule table."""
        m, ex = _model(None)
        m.predict_full(WEEK2_CONTRACT, _meta(), week=7)
        assert ex.calls[0][3] == 7
        m._db.fetch_all.assert_not_called()


class TestTheTickerAndTheScheduleUseDifferentAbbreviations:
    """Found by running the real query against the live table, not by reading code.

    `games` holds LA / JAX / WAS; the tickers the book traded on 2026-09-07 carry
    LAR and JAC (`...SFLAR-LAR`, `...CLEJAC-CLE`). `teams.py` exists for exactly
    this and its docstring says so. Without the mapping the lookup returns zero
    rows for those franchises, and zero rows means refuse — so the fix would have
    silently darkened the Rams, Jaguars and Commanders books instead of
    correcting them. A quieter defect is still a defect.
    """

    def test_a_rams_ticker_queries_the_schedules_abbreviation(self):
        m, ex = _model([(2026, 2)])
        m.predict_full(
            "KXNFLGAME-26SEP10SFLAR-LAR",
            _meta(home_team="LAR", away_team="SF", game_date="2026-09-10"),
        )
        params = m._db.fetch_all.call_args[0][1]
        assert params[0] == "LA", f"queried home_team={params[0]!r}; `games` holds 'LA'"
        assert ex.calls and ex.calls[0][3] == 2

    def test_a_jaguars_ticker_queries_JAX(self):
        m, _ex = _model([(2026, 2)])
        m.predict_full(
            "KXNFLGAME-26SEP13CLEJAC-CLE",
            _meta(home_team="JAC", away_team="CLE", game_date="2026-09-13"),
        )
        assert m._db.fetch_all.call_args[0][1][0] == "JAX"

    def test_the_extractor_still_receives_the_ticker_form(self):
        """The mapping is for the schedule join only. The feature extractor is
        trained on the model's own vocabulary, so translating there would be a
        second, opposite bug."""
        m, ex = _model([(2026, 2)])
        m.predict_full(
            "KXNFLGAME-26SEP10SFLAR-LAR",
            _meta(home_team="LAR", away_team="SF", game_date="2026-09-10"),
        )
        assert ex.calls[0][0] == "LAR"


class TestShapesWithAnOpponentButNoDate:
    """`_SPREAD_PATTERN` and `_TOTAL_PATTERN` set a real ``away_team`` but no
    ``game_date`` — only the dated ``KXNFLGAME-`` branch sets one. Those contracts
    therefore refuse now, where before they were scored with week-1 features.

    That is a deliberate decision, not an oversight, and it is recorded here so
    it stays one. A ticker carrying no date cannot be placed on a schedule, and
    the alternative — look the matchup up season-wide and take whatever comes
    back — is the guessing this change exists to remove. Measured on gmk over
    72h: the book scored 541,890 `KXNFLGAME-` lines and 50 `KXNFL-` lines, all
    of the latter being `-WIN-` season futures that already refused on the
    missing-opponent guard. No spread or total contract is live, so this path is
    dormant; if Kalshi lists one, it refuses loudly in the log rather than
    scoring it wrong.
    """

    def test_a_spread_shape_without_a_game_date_refuses(self):
        m, ex = _model([(2026, 2)])
        meta = ContractMetadata(
            domain="nfl",
            contract_type="spread",
            raw_id="KXNFL-26-SPREAD-KC-BAL--3.0",
            extra={"home_team": "KC", "away_team": "BAL", "season": 2026, "line": -3.0},
        )
        out = m.predict_full(meta.raw_id, meta)
        assert out["confidence"] == 0.0
        assert ex.calls == []
        m._db.fetch_all.assert_not_called()

    def test_the_same_shape_scores_when_a_week_is_supplied(self):
        """The backtester supplies one, so the dormant path is reachable on demand."""
        m, ex = _model(None)
        meta = ContractMetadata(
            domain="nfl",
            contract_type="spread",
            raw_id="KXNFL-26-SPREAD-KC-BAL--3.0",
            extra={"home_team": "KC", "away_team": "BAL", "season": 2026, "line": -3.0},
        )
        m.predict_full(meta.raw_id, meta, week=5)
        assert ex.calls and ex.calls[0][3] == 5

"""NHL contract identity must survive parsing, feature joins, and settlement."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser


@pytest.mark.parametrize(
    "alias,canonical,opponent",
    [
        ("TB", "TBL", "BOS"),
        ("LA", "LAK", "BOS"),
        ("NJ", "NJD", "BOS"),
        ("SJ", "SJS", "BOS"),
        ("TB", "TBL", "LAK"),
        ("NJ", "NJD", "TBL"),
        ("SJ", "SJS", "NJD"),
        ("LA", "LAK", "SJS"),
    ],
)
@pytest.mark.parametrize("is_home", [False, True])
def test_game_contract_joins_features_and_settles_in_database_vocabulary(
    alias, canonical, opponent, is_home
):
    from sibyl.cli.factory import _make_nhl_settler

    away, home = (opponent, alias) if is_home else (alias, opponent)
    ticker = f"KXNHLGAME-26DEC10{away}{home}-{alias}"
    meta = NHLContractParser().parse(ticker)
    assert meta is not None
    home_db, away_db = (canonical, opponent) if is_home else (opponent, canonical)
    assert (meta.extra["home_team"], meta.extra["away_team"]) == (home_db, away_db)
    assert meta.extra["team"] == canonical
    assert meta.extra["is_home"] is is_home

    games = pd.DataFrame(
        [
            {
                "game_date": "2026-12-01",
                "season": 2027,
                "home_team": home_db,
                "away_team": away_db,
                "home_score": 4,
                "away_score": 2,
                "home_shots": 30,
                "away_shots": 20,
                "game_state": "FINAL",
                "game_type": "R",
            }
        ]
    )

    class LearnedHead:
        def predict_proba(self, features):
            assert np.isfinite(features).all()
            return np.array([[0.3, 0.7]])

        def predict(self, features):
            return np.array([2.0])

    model = NHLPredictionModel()
    model._loaded = True
    model._feature_names = ["home_gf_per_game", "away_gf_per_game"]
    model._win_prob_model = model._spread_model = model._total_model = LearnedHead()
    result = model.predict_full(ticker, meta, games_df=games)
    assert result["confidence"] > 0
    assert result["probability"] == pytest.approx(0.7 if is_home else 0.3)

    class FinalGames:
        def fetch_one(self, query, params):
            return (4, 2, "FINAL") if params == ("2026-12-10", home_db, away_db) else None

    assert _make_nhl_settler(db=FinalGames())({ticker}) == [(ticker, is_home)]


@pytest.mark.parametrize(
    "teams,away,home", [("TBBOS", "TBL", "BOS"), ("BOSTB", "BOS", "TBL"), ("NJSJ", "NJD", "SJS")]
)
@pytest.mark.parametrize("suffix", ["TOTAL-O6.5", "PL-{team}-1.5"])
def test_total_and_puck_line_share_the_same_team_split(teams, away, home, suffix):
    team = "TB" if "TB" in teams else "NJ"
    ticker = f"KXNHLGAME-26DEC10{teams}-{suffix.format(team=team)}"
    meta = NHLContractParser().parse(ticker)
    assert meta is not None
    assert (meta.extra["away_team"], meta.extra["home_team"]) == (away, home)


@pytest.mark.parametrize(
    "canonical,alias,normalized",
    [("LAK", "TB", "TBL"), ("TBL", "NJ", "NJD"), ("NJD", "SJ", "SJS"), ("SJS", "LA", "LAK")],
)
@pytest.mark.parametrize("alias_is_home", [False, True])
@pytest.mark.parametrize("market", ["away", "home", "PL-away", "PL-home", "TOTAL-O6.5"])
def test_mixed_canonical_and_short_codes_have_one_game_identity(
    canonical, alias, normalized, alias_is_home, market
):
    away, home = (canonical, alias) if alias_is_home else (alias, canonical)
    away_db, home_db = (canonical, normalized) if alias_is_home else (normalized, canonical)
    if market.startswith("TOTAL"):
        suffix = market
    else:
        team = away if market.endswith("away") else home
        suffix = f"PL-{team}-1.5" if market.startswith("PL") else team
    metadata = NHLContractParser().parse(f"KXNHLGAME-26DEC10{away}{home}-{suffix}")
    assert metadata is not None
    assert (metadata.extra["away_team"], metadata.extra["home_team"]) == (away_db, home_db)
    if not market.startswith("TOTAL"):
        assert metadata.extra["is_home"] is market.endswith("home")


@pytest.mark.parametrize("teams", ["LAKXYZ", "XYZTBL", "NJDABC", "ABCBOS"])
def test_unknown_three_letter_game_team_is_not_a_valid_split(teams):
    assert NHLContractParser().parse(f"KXNHLGAME-26DEC10{teams}-TOTAL-O6.5") is None


@pytest.mark.parametrize(
    "ticker", ["KXNHLGAME-26DEC10BOSTOR-NYR", "KXNHLGAME-26DEC10BOSTOR-PL-NYR-1.5"]
)
def test_team_outside_matchup_is_unparseable(ticker):
    assert NHLContractParser().parse(ticker) is None


@pytest.mark.parametrize("suffix", ["TB", "CONF-E-TB", "DIV-ATL-TB"])
def test_futures_keep_the_simulator_team_vocabulary(suffix):
    meta = NHLContractParser().parse(f"KXNHL-27-{suffix}")
    assert meta is not None
    assert meta.extra["team"] == "TB"


@pytest.fixture
def bracket_model():
    from sibyl.domains.nhl.futures import NHLFuturesModel, PlayoffBracket, PlayoffSimulator
    from sibyl.domains.nhl.ratings import NHLEloRatings

    bracket = PlayoffBracket(
        east_atlantic=("BOS", "TOR", "TB", "FLA"),
        east_metropolitan=("CAR", "NJ", "NYR", "NYI"),
        west_central=("COL", "DAL", "MIN", "WPG"),
        west_pacific=("EDM", "VGK", "LA", "VAN"),
    )
    model = NHLPredictionModel()
    model._futures_model = NHLFuturesModel(PlayoffSimulator(NHLEloRatings(), bracket, n_sims=100))
    model._futures_standings_season = 2026
    return model


@pytest.mark.parametrize("year", [25, 27])
@pytest.mark.parametrize("suffix", ["BOS", "CONF-E-BOS", "DIV-ATL-BOS"])
def test_futures_refuse_contracts_from_a_different_bracket_season(bracket_model, year, suffix):
    ticker = f"KXNHL-{year}-{suffix}"
    meta = NHLContractParser().parse(ticker)
    assert meta is not None
    result = bracket_model.predict_full(ticker, meta)
    assert result["confidence"] == 0
    assert result["probability"] == 0.5


def test_matching_futures_season_still_scores(bracket_model):
    ticker = "KXNHL-26-BOS"
    meta = NHLContractParser().parse(ticker)
    assert meta is not None
    result = bracket_model.predict_full(ticker, meta)
    assert result["confidence"] > 0
    assert result["model_type"] == "futures_cup"

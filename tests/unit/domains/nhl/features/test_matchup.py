"""Tests for NHL MatchupFeatureExtractor."""

from __future__ import annotations

import math
from datetime import date

import pandas as pd
import pytest

from sibyl.domains.nhl.features.matchup import MatchupFeatureExtractor


@pytest.fixture()
def sample_game() -> dict:
    return {
        "home_team": "BOS",
        "away_team": "TOR",
        "season": 2025,
        "game_date": date(2025, 3, 15),
    }


@pytest.fixture()
def games_df() -> pd.DataFrame:
    """4 H2H games: BOS wins 3, TOR wins 1.
    Plus some divisional and conference games."""
    rows = []
    # H2H games (BOS vs TOR)
    for i in range(3):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 1, i + 10),
                "home_team": "BOS",
                "away_team": "TOR",
                "home_score": 4,
                "away_score": 2,
                "game_state": "FINAL",
            }
        )
    rows.append(
        {
            "season": 2025,
            "game_date": date(2025, 2, 5),
            "home_team": "TOR",
            "away_team": "BOS",
            "home_score": 3,
            "away_score": 1,
            "game_state": "FINAL",
        }
    )
    # BOS vs ATL division (BUF, DET, FLA, MTL, OTT, TBL)
    for i, opp in enumerate(["BUF", "DET", "FLA"]):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 2, i + 10),
                "home_team": "BOS",
                "away_team": opp,
                "home_score": 3,
                "away_score": 2,
                "game_state": "FINAL",
            }
        )
    # BOS loses to OTT (division)
    rows.append(
        {
            "season": 2025,
            "game_date": date(2025, 2, 15),
            "home_team": "OTT",
            "away_team": "BOS",
            "home_score": 4,
            "away_score": 1,
            "game_state": "FINAL",
        }
    )
    # TOR vs ATL division
    for i, opp in enumerate(["BUF", "MTL"]):
        rows.append(
            {
                "season": 2025,
                "game_date": date(2025, 2, i + 20),
                "home_team": "TOR",
                "away_team": opp,
                "home_score": 5,
                "away_score": 1,
                "game_state": "FINAL",
            }
        )
    # BOS vs MET conference opponent (different division, same conference)
    rows.append(
        {
            "season": 2025,
            "game_date": date(2025, 2, 25),
            "home_team": "BOS",
            "away_team": "NYR",
            "home_score": 3,
            "away_score": 1,
            "game_state": "FINAL",
        }
    )
    return pd.DataFrame(rows)


class TestMatchupFeatureExtractor:
    def test_feature_names_complete(self, sample_game, games_df):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        expected = {
            "h2h_home_win_pct",
            "h2h_games_played",
            "same_division",
            "same_conference",
            "home_div_win_pct",
            "away_div_win_pct",
            "home_conf_win_pct",
            "away_conf_win_pct",
        }
        assert set(features.keys()) == expected

    def test_feature_count(self):
        ext = MatchupFeatureExtractor()
        assert len(ext._feature_names()) == 8

    def test_same_division_true(self, sample_game, games_df):
        """BOS and TOR are both in ATL division."""
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        assert features["same_division"] == 1.0

    def test_same_conference_true(self, sample_game, games_df):
        """BOS and TOR are both in Eastern conference."""
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        assert features["same_conference"] == 1.0

    def test_same_division_false(self, games_df):
        """Teams from different divisions."""
        game = {
            "home_team": "BOS",
            "away_team": "NYR",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        ext = MatchupFeatureExtractor()
        features = ext.extract(game, games_df)
        # BOS=ATL, NYR=MET -> different divisions
        assert features["same_division"] == 0.0
        # Both still Eastern conference
        assert features["same_conference"] == 1.0

    def test_same_conference_false(self, games_df):
        """Teams from different conferences."""
        game = {
            "home_team": "BOS",
            "away_team": "EDM",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        ext = MatchupFeatureExtractor()
        features = ext.extract(game, games_df)
        # BOS=E, EDM=W
        assert features["same_conference"] == 0.0
        assert features["same_division"] == 0.0

    def test_h2h_games_played(self, sample_game, games_df):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # 4 H2H games
        assert features["h2h_games_played"] == pytest.approx(4.0)

    def test_h2h_home_win_pct(self, sample_game, games_df):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS won 3 of 4 H2H games (3 home wins, 0 away)
        # Actually: BOS won 3 at home. BOS lost 1 at TOR.
        # H2H wins for BOS = 3 (home wins) + 0 (away wins) = 3/4
        assert features["h2h_home_win_pct"] == pytest.approx(3.0 / 4.0)

    def test_h2h_no_previous_meetings(self, games_df):
        """No H2H history -> 0 games, NaN win%."""
        game = {
            "home_team": "BOS",
            "away_team": "EDM",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        ext = MatchupFeatureExtractor()
        features = ext.extract(game, games_df)
        assert features["h2h_games_played"] == pytest.approx(0.0)
        assert math.isnan(features["h2h_home_win_pct"])

    def test_home_div_win_pct(self, sample_game, games_df):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS vs ATL division opponents (excl TOR for div_win_pct):
        # BOS beat BUF, DET, FLA (3 wins), lost to OTT (1 loss)
        # H2H with TOR count as division games too
        # BOS vs TOR: 3 wins, 1 loss
        # Total div games: BUF(W), DET(W), FLA(W), OTT(L), TOR(3W,1L) = 7W / 8G
        # Wait -- TOR is excluded from the div opponent set for BOS's div_win_pct
        # Actually: home_div_teams = ATL teams - BOS = {BUF, DET, FLA, MTL, OTT, TBL, TOR}
        # BOS vs BUF(W), vs DET(W), vs FLA(W), vs OTT(L), vs TOR(3W,1L)
        # = 6W / 8G = 0.75
        assert features["home_div_win_pct"] == pytest.approx(6.0 / 8.0, rel=1e-4)

    def test_away_div_win_pct(self, sample_game, games_df):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # TOR vs ATL division opponents (excl TOR):
        # TOR vs BOS: 1 win (home), 3 losses (away)
        # TOR vs BUF: 1 win, TOR vs MTL: 1 win
        # Total: 3W / 6G = 0.5
        assert features["away_div_win_pct"] == pytest.approx(3.0 / 6.0, rel=1e-4)

    def test_home_conf_win_pct(self, sample_game, games_df):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, games_df)
        # BOS vs all East opponents: BUF(W), DET(W), FLA(W), OTT(L), TOR(3W,1L), NYR(W)
        # = 7W / 9G
        assert features["home_conf_win_pct"] == pytest.approx(7.0 / 9.0, rel=1e-4)

    def test_none_games_df_partial(self, sample_game):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, None)
        # Division/conference flags still set from TEAM_DIVISION/TEAM_CONFERENCE
        assert features["same_division"] == 1.0
        assert features["same_conference"] == 1.0
        # H2H and win% are NaN
        assert math.isnan(features["h2h_home_win_pct"])

    def test_empty_games_df(self, sample_game):
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, pd.DataFrame())
        assert math.isnan(features["h2h_home_win_pct"])
        # Empty games_df -> h2h_games_played stays NaN (extractor returns early)
        assert math.isnan(features["h2h_games_played"])

    def test_excludes_future_games(self, sample_game):
        """Games on or after game_date excluded."""
        df = pd.DataFrame(
            {
                "season": [2025, 2025],
                "game_date": [date(2025, 3, 1), date(2025, 3, 20)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["TOR", "TOR"],
                "home_score": [3, 10],
                "away_score": [2, 0],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, df)
        # Only 1 H2H game before March 15
        assert features["h2h_games_played"] == pytest.approx(1.0)

    def test_season_filtering(self, sample_game):
        """Only games from matching season used."""
        df = pd.DataFrame(
            {
                "season": [2025, 2024],
                "game_date": [date(2025, 1, 10), date(2024, 1, 10)],
                "home_team": ["BOS", "BOS"],
                "away_team": ["TOR", "TOR"],
                "home_score": [4, 10],
                "away_score": [2, 0],
                "game_state": ["FINAL", "FINAL"],
            }
        )
        ext = MatchupFeatureExtractor()
        features = ext.extract(sample_game, df)
        assert features["h2h_games_played"] == pytest.approx(1.0)

    def test_unknown_team_division_nan(self):
        """Unknown team -> NaN for division/conference flags."""
        game = {
            "home_team": "XXX",
            "away_team": "YYY",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        ext = MatchupFeatureExtractor()
        features = ext.extract(game, None)
        assert math.isnan(features["same_division"])
        assert math.isnan(features["same_conference"])

    def test_div_win_pct_no_div_games(self):
        """Team has played no division opponents -> NaN."""
        game = {
            "home_team": "BOS",
            "away_team": "EDM",
            "season": 2025,
            "game_date": date(2025, 3, 15),
        }
        # Only a cross-conference game
        df = pd.DataFrame(
            {
                "season": [2025],
                "game_date": [date(2025, 2, 1)],
                "home_team": ["BOS"],
                "away_team": ["EDM"],
                "home_score": [3],
                "away_score": [2],
                "game_state": ["FINAL"],
            }
        )
        ext = MatchupFeatureExtractor()
        features = ext.extract(game, df)
        # BOS has no ATL division games (EDM is PAC)
        assert math.isnan(features["home_div_win_pct"])

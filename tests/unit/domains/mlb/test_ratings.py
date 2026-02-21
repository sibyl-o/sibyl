"""Tests for MLBEloRatings — Elo rating system for MLB teams."""

from __future__ import annotations

from sibyl.domains.mlb.ratings import (
    DEFAULT_RATING,
    HOME_ADVANTAGE,
    K_FACTOR,
    MLBEloRatings,
    MLBGameResult,
)


class TestInit:
    def test_default_rating_for_unknown_team(self):
        elo = MLBEloRatings()
        assert elo.get_rating("NYY") == DEFAULT_RATING

    def test_set_and_get_rating(self):
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1600)
        assert elo.get_rating("NYY") == 1600

    def test_snapshot_returns_copy(self):
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1600)
        snap = elo.snapshot()
        snap["NYY"] = 9999
        assert elo.get_rating("NYY") == 1600


class TestWinProbability:
    def test_equal_teams_home_advantage(self):
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1500)
        elo.set_rating("BOS", 1500)
        prob = elo.win_probability("NYY", "BOS")
        assert 0.52 < prob < 0.56  # HFA ~54%

    def test_equal_teams_neutral(self):
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1500)
        elo.set_rating("BOS", 1500)
        prob = elo.win_probability("NYY", "BOS", neutral=True)
        assert abs(prob - 0.5) < 1e-6

    def test_stronger_team_higher_probability(self):
        elo = MLBEloRatings()
        elo.set_rating("LAD", 1600)
        elo.set_rating("MIA", 1400)
        prob = elo.win_probability("LAD", "MIA", neutral=True)
        assert prob > 0.7

    def test_no_home_advantage_when_disabled(self):
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1500)
        elo.set_rating("BOS", 1500)
        prob = elo.win_probability("NYY", "BOS", home=False)
        assert abs(prob - 0.5) < 1e-6


class TestUpdate:
    def test_winner_gains_loser_loses(self):
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1500)
        elo.set_rating("BOS", 1500)
        game = MLBGameResult("NYY", "BOS", 5, 3)
        elo.update(game)
        assert elo.get_rating("NYY") > 1500
        assert elo.get_rating("BOS") < 1500

    def test_k_factor_is_4(self):
        assert K_FACTOR == 4

    def test_home_advantage_is_24(self):
        assert HOME_ADVANTAGE == 24

    def test_playoff_k_factor_higher(self):
        elo1 = MLBEloRatings()
        elo1.set_rating("NYY", 1500)
        elo1.set_rating("BOS", 1500)
        reg_game = MLBGameResult("NYY", "BOS", 5, 2, game_type="REG")
        elo1.update(reg_game)
        reg_delta = elo1.get_rating("NYY") - 1500

        elo2 = MLBEloRatings()
        elo2.set_rating("NYY", 1500)
        elo2.set_rating("BOS", 1500)
        playoff_game = MLBGameResult("NYY", "BOS", 5, 2, game_type="WS")
        elo2.update(playoff_game)
        playoff_delta = elo2.get_rating("NYY") - 1500

        assert playoff_delta > reg_delta

    def test_zero_sum_updates(self):
        """Rating changes should sum to zero (for reg games without OT)."""
        elo = MLBEloRatings()
        elo.set_rating("NYY", 1500)
        elo.set_rating("BOS", 1500)
        game = MLBGameResult("NYY", "BOS", 5, 3)
        elo.update(game)
        total = elo.get_rating("NYY") + elo.get_rating("BOS")
        assert abs(total - 3000) < 1e-10


class TestBlowoutDampening:
    def test_blowout_moves_ratings_more(self):
        elo1 = MLBEloRatings()
        elo1.set_rating("NYY", 1500)
        elo1.set_rating("BOS", 1500)
        close_game = MLBGameResult("NYY", "BOS", 3, 2)
        elo1.update(close_game)
        close_delta = elo1.get_rating("NYY") - 1500

        elo2 = MLBEloRatings()
        elo2.set_rating("NYY", 1500)
        elo2.set_rating("BOS", 1500)
        blowout = MLBGameResult("NYY", "BOS", 12, 1)
        elo2.update(blowout)
        blowout_delta = elo2.get_rating("NYY") - 1500

        assert blowout_delta > close_delta

    def test_dampening_for_large_elo_diff(self):
        """Large Elo difference should dampen the MOV multiplier."""
        elo1 = MLBEloRatings()
        elo1.set_rating("NYY", 1500)
        elo1.set_rating("BOS", 1500)
        game1 = MLBGameResult("NYY", "BOS", 8, 2)
        elo1.update(game1)
        even_delta = elo1.get_rating("NYY") - 1500

        elo2 = MLBEloRatings()
        elo2.set_rating("LAD", 1700)
        elo2.set_rating("MIA", 1300)
        game2 = MLBGameResult("LAD", "MIA", 8, 2)
        elo2.update(game2)
        lopsided_delta = elo2.get_rating("LAD") - 1700

        # Dampened — expected win already high so delta is smaller
        assert lopsided_delta < even_delta


class TestRegression:
    def test_regress_toward_mean(self):
        elo = MLBEloRatings()
        elo.set_rating("LAD", 1600)
        elo.set_rating("MIA", 1400)
        elo.regress_to_mean()
        assert 1500 < elo.get_rating("LAD") < 1600
        assert 1400 < elo.get_rating("MIA") < 1500

    def test_process_season_triggers_regression(self):
        elo = MLBEloRatings()
        elo.set_rating("LAD", 1600)
        elo.process_season([], season=2024)
        pre = elo.get_rating("LAD")
        elo.process_season([], season=2025)
        assert elo.get_rating("LAD") < pre

    def test_top_teams_sorted(self):
        elo = MLBEloRatings()
        elo.set_rating("LAD", 1600)
        elo.set_rating("NYY", 1550)
        elo.set_rating("MIA", 1400)
        top = elo.top_teams(n=2)
        assert len(top) == 2
        assert top[0][0] == "LAD"
        assert top[1][0] == "NYY"

"""Tests for NHLEloRatings — Elo rating system for NHL teams."""

from __future__ import annotations

from sibyl.domains.nhl.ratings import (
    DEFAULT_RATING,
    HOME_ADVANTAGE,
    K_FACTOR,
    NHLEloRatings,
    NHLGameResult,
)


class TestInit:
    def test_default_rating_for_unknown_team(self):
        elo = NHLEloRatings()
        assert elo.get_rating("TOR") == DEFAULT_RATING

    def test_set_and_get_rating(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1600)
        assert elo.get_rating("TOR") == 1600

    def test_snapshot_returns_copy(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1600)
        snap = elo.snapshot()
        snap["TOR"] = 9999
        assert elo.get_rating("TOR") == 1600


class TestWinProbability:
    def test_equal_teams_home_advantage(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1500)
        elo.set_rating("MTL", 1500)
        prob = elo.win_probability("TOR", "MTL")
        assert 0.53 < prob < 0.57  # HFA ~55%

    def test_equal_teams_neutral(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1500)
        elo.set_rating("MTL", 1500)
        prob = elo.win_probability("TOR", "MTL", neutral=True)
        assert abs(prob - 0.5) < 1e-6

    def test_stronger_team_higher_probability(self):
        elo = NHLEloRatings()
        elo.set_rating("EDM", 1600)
        elo.set_rating("ANA", 1400)
        prob = elo.win_probability("EDM", "ANA", neutral=True)
        assert prob > 0.7

    def test_no_home_advantage_when_disabled(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1500)
        elo.set_rating("MTL", 1500)
        prob = elo.win_probability("TOR", "MTL", home=False)
        assert abs(prob - 0.5) < 1e-6


class TestUpdate:
    def test_winner_gains_loser_loses(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1500)
        elo.set_rating("MTL", 1500)
        game = NHLGameResult("TOR", "MTL", 4, 2)
        elo.update(game)
        assert elo.get_rating("TOR") > 1500
        assert elo.get_rating("MTL") < 1500

    def test_k_factor_is_8(self):
        assert K_FACTOR == 8

    def test_home_advantage_is_30(self):
        assert HOME_ADVANTAGE == 30

    def test_playoff_k_factor_higher(self):
        elo1 = NHLEloRatings()
        elo1.set_rating("EDM", 1500)
        elo1.set_rating("DAL", 1500)
        reg_game = NHLGameResult("EDM", "DAL", 3, 1, game_type="REG")
        elo1.update(reg_game)
        reg_delta = elo1.get_rating("EDM") - 1500

        elo2 = NHLEloRatings()
        elo2.set_rating("EDM", 1500)
        elo2.set_rating("DAL", 1500)
        playoff_game = NHLGameResult("EDM", "DAL", 3, 1, game_type="R1")
        elo2.update(playoff_game)
        playoff_delta = elo2.get_rating("EDM") - 1500

        assert playoff_delta > reg_delta

    def test_blowout_moves_ratings_more(self):
        elo1 = NHLEloRatings()
        elo1.set_rating("TOR", 1500)
        elo1.set_rating("MTL", 1500)
        close_game = NHLGameResult("TOR", "MTL", 2, 1)
        elo1.update(close_game)
        close_delta = elo1.get_rating("TOR") - 1500

        elo2 = NHLEloRatings()
        elo2.set_rating("TOR", 1500)
        elo2.set_rating("MTL", 1500)
        blowout = NHLGameResult("TOR", "MTL", 7, 1)
        elo2.update(blowout)
        blowout_delta = elo2.get_rating("TOR") - 1500

        assert blowout_delta > close_delta


class TestOvertimeHandling:
    def test_ot_loss_gets_partial_credit(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1500)
        elo.set_rating("MTL", 1500)
        ot_game = NHLGameResult("TOR", "MTL", 3, 4, overtime=True)
        elo.update(ot_game)
        # TOR lost in OT but gets 0.4 credit — shouldn't drop as much
        reg_elo = NHLEloRatings()
        reg_elo.set_rating("TOR", 1500)
        reg_elo.set_rating("MTL", 1500)
        reg_game = NHLGameResult("TOR", "MTL", 3, 4, overtime=False)
        reg_elo.update(reg_game)
        assert elo.get_rating("TOR") > reg_elo.get_rating("TOR")

    def test_regulation_loss_no_partial_credit(self):
        elo = NHLEloRatings()
        elo.set_rating("TOR", 1500)
        elo.set_rating("MTL", 1500)
        game = NHLGameResult("TOR", "MTL", 2, 5, overtime=False)
        elo.update(game)
        assert elo.get_rating("TOR") < 1500


class TestRegression:
    def test_regress_toward_mean(self):
        elo = NHLEloRatings()
        elo.set_rating("EDM", 1600)
        elo.set_rating("ANA", 1400)
        elo.regress_to_mean()
        assert 1500 < elo.get_rating("EDM") < 1600
        assert 1400 < elo.get_rating("ANA") < 1500

    def test_process_season_triggers_regression(self):
        elo = NHLEloRatings()
        elo.set_rating("EDM", 1600)
        elo.process_season([], season=2024)
        pre = elo.get_rating("EDM")
        elo.process_season([], season=2025)
        assert elo.get_rating("EDM") < pre

    def test_top_teams_sorted(self):
        elo = NHLEloRatings()
        elo.set_rating("EDM", 1600)
        elo.set_rating("TOR", 1550)
        elo.set_rating("ANA", 1400)
        top = elo.top_teams(n=2)
        assert len(top) == 2
        assert top[0][0] == "EDM"
        assert top[1][0] == "TOR"

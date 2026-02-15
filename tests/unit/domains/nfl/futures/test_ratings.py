"""Tests for NFL Elo power ratings."""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.futures.ratings import (
    DEFAULT_RATING,
    EloRatings,
    GameResult,
    HOME_ADVANTAGE,
)


@pytest.fixture
def elo() -> EloRatings:
    return EloRatings()


# ============================================================
# Basic ratings
# ============================================================


class TestBasicRatings:
    def test_default_rating(self, elo: EloRatings):
        assert elo.get_rating("KC") == DEFAULT_RATING

    def test_set_rating(self, elo: EloRatings):
        elo.set_rating("KC", 1600)
        assert elo.get_rating("KC") == 1600

    def test_snapshot(self, elo: EloRatings):
        elo.set_rating("KC", 1600)
        elo.set_rating("BUF", 1550)
        snap = elo.snapshot()
        assert snap == {"KC": 1600, "BUF": 1550}
        # Snapshot is a copy
        snap["KC"] = 9999
        assert elo.get_rating("KC") == 1600


# ============================================================
# Win probability
# ============================================================


class TestWinProbability:
    def test_equal_teams_with_home_advantage(self, elo: EloRatings):
        """Equal teams: home team should have ~57% win probability."""
        prob = elo.win_probability("KC", "BUF")
        assert 0.55 < prob < 0.60

    def test_equal_teams_neutral_site(self, elo: EloRatings):
        """Equal teams on neutral site = 50%."""
        prob = elo.win_probability("KC", "BUF", neutral=True)
        assert prob == pytest.approx(0.5, abs=0.001)

    def test_better_team_higher_prob(self, elo: EloRatings):
        elo.set_rating("KC", 1650)
        elo.set_rating("NYJ", 1350)
        prob = elo.win_probability("KC", "NYJ")
        assert prob > 0.80

    def test_worse_team_lower_prob(self, elo: EloRatings):
        elo.set_rating("KC", 1650)
        elo.set_rating("NYJ", 1350)
        prob = elo.win_probability("NYJ", "KC")
        assert prob < 0.30

    def test_probability_symmetry(self, elo: EloRatings):
        """P(A beats B neutral) + P(B beats A neutral) = 1."""
        elo.set_rating("KC", 1600)
        elo.set_rating("BUF", 1550)
        p_kc = elo.win_probability("KC", "BUF", neutral=True)
        p_buf = elo.win_probability("BUF", "KC", neutral=True)
        assert p_kc + p_buf == pytest.approx(1.0, abs=0.001)

    def test_no_home_advantage_flag(self, elo: EloRatings):
        """home=False disables HFA even without neutral flag."""
        p_with = elo.win_probability("KC", "BUF", home=True)
        p_without = elo.win_probability("KC", "BUF", home=False)
        assert p_with > p_without


# ============================================================
# Expected spread
# ============================================================


class TestExpectedSpread:
    def test_equal_teams(self, elo: EloRatings):
        """Equal teams: spread = HFA / 25 ≈ 1.9."""
        spread = elo.expected_spread("KC", "BUF")
        assert spread == pytest.approx(HOME_ADVANTAGE / 25.0, abs=0.1)

    def test_neutral_site(self, elo: EloRatings):
        spread = elo.expected_spread("KC", "BUF", neutral=True)
        assert spread == pytest.approx(0.0, abs=0.1)

    def test_better_team_positive_spread(self, elo: EloRatings):
        elo.set_rating("KC", 1600)
        elo.set_rating("NYJ", 1400)
        spread = elo.expected_spread("KC", "NYJ")
        assert spread > 5.0  # KC favored by ~8+ points


# ============================================================
# Update (single game)
# ============================================================


class TestUpdate:
    def test_winner_gains_rating(self, elo: EloRatings):
        elo.set_rating("KC", 1500)
        elo.set_rating("BUF", 1500)
        game = GameResult("KC", "BUF", 27, 20)
        elo.update(game)
        assert elo.get_rating("KC") > 1500
        assert elo.get_rating("BUF") < 1500

    def test_loser_loses_rating(self, elo: EloRatings):
        elo.set_rating("KC", 1500)
        elo.set_rating("BUF", 1500)
        game = GameResult("KC", "BUF", 10, 30)
        elo.update(game)
        assert elo.get_rating("KC") < 1500
        assert elo.get_rating("BUF") > 1500

    def test_zero_sum(self, elo: EloRatings):
        """Total Elo is conserved after an update."""
        elo.set_rating("KC", 1550)
        elo.set_rating("BUF", 1450)
        total_before = elo.get_rating("KC") + elo.get_rating("BUF")
        game = GameResult("KC", "BUF", 24, 17)
        elo.update(game)
        total_after = elo.get_rating("KC") + elo.get_rating("BUF")
        assert total_before == pytest.approx(total_after, abs=0.01)

    def test_upset_bigger_swing(self, elo: EloRatings):
        """Upset results in bigger rating change than expected win."""
        elo.set_rating("KC", 1600)
        elo.set_rating("NYJ", 1400)

        # Expected result: KC wins
        elo_expected = EloRatings(ratings=elo.snapshot())
        elo_expected.update(GameResult("KC", "NYJ", 24, 17))
        kc_change_expected = abs(elo_expected.get_rating("KC") - 1600)

        # Upset: NYJ wins
        elo_upset = EloRatings(ratings=elo.snapshot())
        elo_upset.update(GameResult("KC", "NYJ", 10, 24))
        kc_change_upset = abs(elo_upset.get_rating("KC") - 1600)

        assert kc_change_upset > kc_change_expected

    def test_tie(self, elo: EloRatings):
        """Tie moves ratings slightly (home team was expected to win)."""
        elo.set_rating("KC", 1500)
        elo.set_rating("BUF", 1500)
        game = GameResult("KC", "BUF", 20, 20)
        elo.update(game)
        # Home team expected to win, so tie costs them slightly
        assert elo.get_rating("KC") < 1500
        assert elo.get_rating("BUF") > 1500

    def test_playoff_higher_k(self, elo: EloRatings):
        """Playoff games have larger rating changes."""
        elo1 = EloRatings(ratings={"KC": 1500, "BUF": 1500})
        elo2 = EloRatings(ratings={"KC": 1500, "BUF": 1500})

        reg = GameResult("KC", "BUF", 24, 17, game_type="REG")
        playoff = GameResult("KC", "BUF", 24, 17, game_type="DIV")

        elo1.update(reg)
        elo2.update(playoff)

        reg_change = abs(elo1.get_rating("KC") - 1500)
        playoff_change = abs(elo2.get_rating("KC") - 1500)
        assert playoff_change > reg_change


# ============================================================
# Regression to mean
# ============================================================


class TestRegression:
    def test_regress_toward_1500(self, elo: EloRatings):
        elo.set_rating("KC", 1650)
        elo.regress_to_mean()
        rating = elo.get_rating("KC")
        assert 1500 < rating < 1650

    def test_regression_amount(self, elo: EloRatings):
        """Regression is 1/3 toward mean."""
        elo.set_rating("KC", 1650)
        elo.regress_to_mean()
        expected = 1500 * (1 / 3) + 1650 * (2 / 3)
        assert elo.get_rating("KC") == pytest.approx(expected, abs=0.01)


# ============================================================
# Process season
# ============================================================


class TestProcessSeason:
    def test_process_updates_ratings(self, elo: EloRatings):
        games = [
            GameResult("KC", "BUF", 27, 20),
            GameResult("BUF", "NYJ", 31, 10),
        ]
        elo.process_season(games, season=2025)
        # KC should be above default after winning
        assert elo.get_rating("KC") > DEFAULT_RATING

    def test_new_season_triggers_regression(self, elo: EloRatings):
        elo.set_rating("KC", 1650)
        elo.process_season([], season=2024)
        # No regression yet (first season)
        assert elo.get_rating("KC") == 1650

        elo.process_season([], season=2025)
        # New season triggers regression
        assert elo.get_rating("KC") < 1650


# ============================================================
# Offseason adjustments
# ============================================================


class TestOffseasonAdjustments:
    def test_new_hc_penalty(self, elo: EloRatings):
        elo.set_rating("NYJ", 1500)
        elo.apply_offseason_adjustments(
            coaching_changes={"NYJ": "new_hc"},
        )
        assert elo.get_rating("NYJ") == pytest.approx(1470, abs=1)

    def test_extreme_regression(self, elo: EloRatings):
        """Very high-rated team gets extra regression."""
        elo.set_rating("KC", 1700)  # 200 above mean
        elo.apply_offseason_adjustments()
        # Should regress extra: 1700 - (200 * 0.1) = 1680
        assert elo.get_rating("KC") == pytest.approx(1680, abs=1)

    def test_extreme_regression_low(self, elo: EloRatings):
        """Very low-rated team gets pulled up."""
        elo.set_rating("NYJ", 1300)  # 200 below mean
        elo.apply_offseason_adjustments()
        # Should regress toward mean: 1300 - (-200 * 0.1) = 1320
        assert elo.get_rating("NYJ") == pytest.approx(1320, abs=1)

    def test_no_changes(self, elo: EloRatings):
        """No coaching changes = no change for average teams."""
        elo.set_rating("KC", 1500)
        elo.apply_offseason_adjustments()
        assert elo.get_rating("KC") == 1500


# ============================================================
# Top teams
# ============================================================


class TestTopTeams:
    def test_top_teams_sorted(self, elo: EloRatings):
        elo.set_rating("KC", 1650)
        elo.set_rating("BUF", 1600)
        elo.set_rating("NYJ", 1400)
        top = elo.top_teams(2)
        assert len(top) == 2
        assert top[0] == ("KC", 1650)
        assert top[1] == ("BUF", 1600)

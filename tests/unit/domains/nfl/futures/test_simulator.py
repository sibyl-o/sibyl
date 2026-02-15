"""Tests for NFL Monte Carlo season simulator."""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.futures.ratings import EloRatings
from sibyl.domains.nfl.futures.simulator import (
    NFL_DIVISIONS,
    ScheduleGame,
    SeasonSimulator,
    TEAM_TO_CONFERENCE,
    TEAM_TO_DIVISION,
)


def _make_schedule() -> list[ScheduleGame]:
    """Create a minimal round-robin schedule for testing.

    Each team plays every other team in its division twice (home + away)
    = 6 games per team. Enough for meaningful standings.
    """
    games = []
    week = 1
    for div_teams in NFL_DIVISIONS.values():
        for i, home in enumerate(div_teams):
            for away in div_teams[i + 1:]:
                games.append(ScheduleGame(home, away, week))
                games.append(ScheduleGame(away, home, week + 1))
                week += 2
    return games


@pytest.fixture
def balanced_elo() -> EloRatings:
    """All teams at default rating."""
    elo = EloRatings()
    for teams in NFL_DIVISIONS.values():
        for team in teams:
            elo.set_rating(team, 1500)
    return elo


@pytest.fixture
def skewed_elo() -> EloRatings:
    """KC much better than others, NYJ much worse."""
    elo = EloRatings()
    for teams in NFL_DIVISIONS.values():
        for team in teams:
            elo.set_rating(team, 1500)
    elo.set_rating("KC", 1700)   # Elite team
    elo.set_rating("BUF", 1650)  # Very good
    elo.set_rating("DET", 1630)  # Very good NFC
    elo.set_rating("NYJ", 1300)  # Bad team
    elo.set_rating("CAR", 1320)  # Bad team NFC
    return elo


# ============================================================
# NFL structure
# ============================================================


class TestNFLStructure:
    def test_32_teams(self):
        all_teams = set()
        for teams in NFL_DIVISIONS.values():
            all_teams.update(teams)
        assert len(all_teams) == 32

    def test_8_divisions(self):
        assert len(NFL_DIVISIONS) == 8

    def test_4_per_division(self):
        for div, teams in NFL_DIVISIONS.items():
            assert len(teams) == 4, f"{div} has {len(teams)} teams"

    def test_team_to_division_mapping(self):
        assert TEAM_TO_DIVISION["KC"] == "AFC_WEST"
        assert TEAM_TO_DIVISION["DET"] == "NFC_NORTH"

    def test_team_to_conference_mapping(self):
        assert TEAM_TO_CONFERENCE["KC"] == "AFC"
        assert TEAM_TO_CONFERENCE["DET"] == "NFC"


# ============================================================
# Simulation basics
# ============================================================


class TestSimulationBasics:
    def test_deterministic_with_seed(self, balanced_elo: EloRatings):
        schedule = _make_schedule()
        sim1 = SeasonSimulator(balanced_elo, schedule)
        sim2 = SeasonSimulator(balanced_elo, schedule)
        r1 = sim1.simulate(n_sims=100, seed=42)
        r2 = sim2.simulate(n_sims=100, seed=42)
        assert r1.super_bowl_probs == r2.super_bowl_probs

    def test_different_seeds_different_results(
        self, balanced_elo: EloRatings,
    ):
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        r1 = sim.simulate(n_sims=100, seed=42)
        r2 = sim.simulate(n_sims=100, seed=99)
        # With balanced teams, results should differ by seed
        assert r1.super_bowl_probs != r2.super_bowl_probs

    def test_all_probs_sum_to_one(self, balanced_elo: EloRatings):
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        total = sum(results.super_bowl_probs.values())
        assert total == pytest.approx(1.0, abs=0.01)


# ============================================================
# Probability distributions
# ============================================================


class TestProbabilityDistributions:
    def test_better_team_higher_sb_prob(self, skewed_elo: EloRatings):
        """KC (1700 Elo) should have higher SB prob than NYJ (1300)."""
        schedule = _make_schedule()
        sim = SeasonSimulator(skewed_elo, schedule)
        results = sim.simulate(n_sims=2000, seed=42)
        assert results.super_bowl_probs.get("KC", 0) > \
            results.super_bowl_probs.get("NYJ", 0)

    def test_better_team_higher_conf_prob(self, skewed_elo: EloRatings):
        schedule = _make_schedule()
        sim = SeasonSimulator(skewed_elo, schedule)
        results = sim.simulate(n_sims=2000, seed=42)
        assert results.conference_probs.get("KC", 0) > \
            results.conference_probs.get("NYJ", 0)

    def test_better_team_more_wins(self, skewed_elo: EloRatings):
        schedule = _make_schedule()
        sim = SeasonSimulator(skewed_elo, schedule)
        results = sim.simulate(n_sims=2000, seed=42)
        assert results.mean_wins("KC") > results.mean_wins("NYJ")

    def test_balanced_teams_roughly_equal(
        self, balanced_elo: EloRatings,
    ):
        """With equal ratings, each team should have ~1/32 SB prob."""
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=5000, seed=42)
        probs = results.super_bowl_probs
        # With 32 teams, each should be ~3.1%. Allow wide range.
        for team, prob in probs.items():
            assert prob > 0.005, f"{team} has {prob:.3f} (too low)"
            assert prob < 0.10, f"{team} has {prob:.3f} (too high)"


# ============================================================
# Win totals
# ============================================================


class TestWinTotals:
    def test_win_total_distribution(self, balanced_elo: EloRatings):
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        dist = results.win_total_distribution("KC")
        # Should be a non-empty distribution
        assert len(dist) > 0
        assert sum(dist.values()) == pytest.approx(1.0, abs=0.01)

    def test_over_under_complementary(
        self, balanced_elo: EloRatings,
    ):
        """P(over) + P(under) should ≈ 1.0 (ignoring pushes)."""
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        over = results.win_total_over_prob("KC", 3.5)
        under = results.win_total_under_prob("KC", 3.5)
        # .5 lines avoid pushes, so should sum exactly to 1
        assert over + under == pytest.approx(1.0, abs=0.01)

    def test_good_team_over_likely(self, skewed_elo: EloRatings):
        """KC with 1700 Elo should easily go over 3 wins."""
        schedule = _make_schedule()
        sim = SeasonSimulator(skewed_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        over_prob = results.win_total_over_prob("KC", 3.5)
        assert over_prob > 0.7

    def test_bad_team_under_likely(self, skewed_elo: EloRatings):
        """NYJ with 1300 Elo should go under 3 wins."""
        schedule = _make_schedule()
        sim = SeasonSimulator(skewed_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        under_prob = results.win_total_under_prob("NYJ", 3.5)
        assert under_prob > 0.5

    def test_mean_wins(self, balanced_elo: EloRatings):
        """Balanced teams should average ~3 wins in 6-game schedule."""
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        avg = results.mean_wins("KC")
        # 6 division games, ~50% win rate (plus HFA)
        assert 2.0 < avg < 4.5


# ============================================================
# Playoffs
# ============================================================


class TestPlayoffs:
    def test_playoff_probs_sum(self, balanced_elo: EloRatings):
        """14 teams make playoffs per season (7 AFC + 7 NFC)."""
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        total_playoff_apps = sum(results.playoff_probs.values())
        # 14 teams * 1.0 per sim = 14.0 total probability mass
        assert total_playoff_apps == pytest.approx(14.0, abs=0.5)

    def test_division_winners(self, balanced_elo: EloRatings):
        """8 division winners per season."""
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        total_div = sum(results.division_probs.values())
        assert total_div == pytest.approx(8.0, abs=0.5)

    def test_conference_winners(self, balanced_elo: EloRatings):
        """2 conference winners per season."""
        schedule = _make_schedule()
        sim = SeasonSimulator(balanced_elo, schedule)
        results = sim.simulate(n_sims=1000, seed=42)
        total_conf = sum(results.conference_probs.values())
        assert total_conf == pytest.approx(2.0, abs=0.1)

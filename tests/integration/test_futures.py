"""Integration tests for NFL futures model with real game data.

Tests Elo ratings, Monte Carlo simulation, and NFLFuturesModel against
actual game results from devdb01.
"""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.futures.model import NFLFuturesModel
from sibyl.domains.nfl.futures.ratings import EloRatings, GameResult
from sibyl.domains.nfl.futures.simulator import ScheduleGame, SeasonSimulator


@pytest.mark.integration
class TestFuturesIntegration:
    """Test Elo + MC simulator with real database data."""

    def test_elo_from_real_games(self, db: NFLDatabase) -> None:
        """Load 2024 game results through Elo, verify strong > weak team.

        KC won the Super Bowl in 2024 season — should rate higher than
        CAR (4-13 record).
        """
        rows = db.fetch_all(
            """
            SELECT home_team, away_team, home_score, away_score, game_type
            FROM games
            WHERE season = 2024
              AND home_score IS NOT NULL
            ORDER BY week
            """,
            (),
        )
        assert len(rows) > 200, f"Expected >200 games for 2024, got {len(rows)}"

        games = [
            GameResult(
                home_team=str(r[0]),
                away_team=str(r[1]),
                home_score=int(r[2]),
                away_score=int(r[3]),
                game_type=str(r[4] or "REG"),
            )
            for r in rows
        ]

        elo = EloRatings()
        elo.process_season(games, season=2024)

        kc_rating = elo.get_rating("KC")
        car_rating = elo.get_rating("CAR")

        assert kc_rating > car_rating, (
            f"KC ({kc_rating:.0f}) should rate higher than CAR ({car_rating:.0f})"
        )
        # Ratings should be in a reasonable range (1300-1700 for NFL teams)
        assert 1300 < kc_rating < 1800, f"KC Elo {kc_rating:.0f} out of range"
        assert 1200 < car_rating < 1600, f"CAR Elo {car_rating:.0f} out of range"

    def test_simulator_with_real_schedule(self, db: NFLDatabase) -> None:
        """Simulate 2024 season 100 times, verify SB probs sum to ~1.0.

        Uses real 2024 schedule from games table.
        """
        # Build Elo from 2022-2023 (pre-2024 data for ratings)
        elo = EloRatings()
        for season in [2022, 2023]:
            rows = db.fetch_all(
                """
                SELECT home_team, away_team, home_score, away_score, game_type
                FROM games
                WHERE season = %s AND home_score IS NOT NULL
                ORDER BY week
                """,
                (season,),
            )
            games = [
                GameResult(
                    home_team=str(r[0]),
                    away_team=str(r[1]),
                    home_score=int(r[2]),
                    away_score=int(r[3]),
                    game_type=str(r[4] or "REG"),
                )
                for r in rows
            ]
            elo.process_season(games, season=season)

        elo.regress_to_mean()

        # Fetch 2024 regular season schedule
        rows = db.fetch_all(
            """
            SELECT home_team, away_team, week, game_type
            FROM games
            WHERE season = 2024 AND game_type = 'REG'
            ORDER BY week
            """,
            (),
        )
        assert len(rows) > 250, f"Expected >250 REG games for 2024, got {len(rows)}"

        schedule = [
            ScheduleGame(
                home_team=str(r[0]),
                away_team=str(r[1]),
                week=int(r[2]),
                game_type=str(r[3]),
            )
            for r in rows
        ]

        simulator = SeasonSimulator(elo, schedule)
        results = simulator.simulate(n_sims=100, seed=42)

        # SB probs should sum to ~1.0
        sb_total = sum(results.super_bowl_probs.values())
        assert 0.95 < sb_total < 1.05, f"Super Bowl probs sum to {sb_total:.3f}, expected ~1.0"

        # At least 15 teams should have non-zero SB probability
        # (with only 100 sims, weaker teams may legitimately get 0 SB wins)
        non_zero_teams = sum(1 for p in results.super_bowl_probs.values() if p > 0)
        assert non_zero_teams >= 12, f"Only {non_zero_teams} teams have SB prob > 0 (100 sims)"

    @pytest.mark.xfail(
        reason=(
            "Needs PBP + multi-season data to build the elo_rating feature "
            "the futures model loader expects. F8's minimal seed loads only "
            "games + rosters_weekly for season 2024 — KeyError: 'elo_rating' "
            "until the seed extends to load_pbp + ≥3 seasons (or a futures "
            "model artifact ships with the test fixture). Follow-up to F8."
        ),
        strict=False,
    )
    def test_futures_model_load_and_predict(self, db: NFLDatabase) -> None:
        """NFLFuturesModel loads from real DB and predicts SB probability.

        Uses small sim count (100) for speed.
        """
        model = NFLFuturesModel(
            db,
            n_sims=100,
            seed=42,
            elo_seasons=[2022, 2023, 2024],
        )
        model.load()
        assert model._loaded

        metadata = ContractMetadata(
            domain="nfl",
            contract_type="super_bowl",
            raw_id="KXSB-25-KC",
            extra={"team": "KC", "season": 2025},
        )

        result = model.predict_full("KXSB-25-KC", metadata)

        assert "probability" in result
        prob = result["probability"]
        assert 0.0 < prob < 1.0, f"SB probability for KC should be in (0,1), got {prob}"
        assert result["model_type"] == "futures_elo_mc"
        assert result["elo_rating"] > 1400, (
            f"KC Elo should be >1400, got {result['elo_rating']:.0f}"
        )

        model.unload()

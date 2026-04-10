"""
NFL futures prediction model.

Wraps the Elo ratings + Monte Carlo season simulator to implement the
PredictionModel interface. Handles all NFL futures contract types:
Super Bowl winner, conference champion, division winner, win totals.

For game-level contracts (spread, total, win), delegates to the
standard NFLPredictionModel.

Usage:
    from sibyl.domains.nfl.futures.model import NFLFuturesModel

    model = NFLFuturesModel(db=db)
    model.load()
    prob = model.predict("KXSB-26-KC", metadata)
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.base import ContractMetadata, PredictionModel
from sibyl.domains.nfl.db import NFLDatabase
from sibyl.domains.nfl.futures.ratings import EloRatings, GameResult
from sibyl.domains.nfl.futures.simulator import (
    ScheduleGame,
    SeasonSimulator,
    SimulationResults,
)
from sibyl.domains.nfl.teams import normalize_team

logger = logging.getLogger(__name__)

# Contract types handled by the futures model
_FUTURES_TYPES = frozenset(
    {
        "super_bowl",
        "afc_championship",
        "nfc_championship",
        "division",
        "mvp",
        "win_total",
    }
)

# Default simulation parameters
DEFAULT_N_SIMS = 10_000
DEFAULT_SEED = 42


class NFLFuturesModel(PredictionModel):
    """NFL futures prediction via Elo + Monte Carlo simulation.

    Builds Elo ratings from historical game results, then simulates
    the target season N times to derive futures probabilities.

    Caches simulation results per season — re-simulates only when
    ratings change or a new season is requested.
    """

    def __init__(
        self,
        db: NFLDatabase,
        *,
        n_sims: int = DEFAULT_N_SIMS,
        seed: int | None = DEFAULT_SEED,
        elo_seasons: list[int] | None = None,
    ) -> None:
        self._db = db
        self._n_sims = n_sims
        self._seed = seed
        self._elo_seasons = elo_seasons or list(range(2020, 2026))
        self._ratings = EloRatings()
        self._cache: dict[int, SimulationResults] = {}
        self._loaded = False

    def load(self) -> None:
        """Build Elo ratings from historical game results."""
        if self._loaded:
            return

        for season in self._elo_seasons:
            games = self._fetch_game_results(season)
            if games:
                self._ratings.process_season(games, season=season)
                logger.info(
                    "Processed %d games for season %d",
                    len(games),
                    season,
                )

        top = self._ratings.top_teams(5)
        logger.info(
            "Elo ratings loaded. Top 5: %s",
            ", ".join(f"{t}={r:.0f}" for t, r in top),
        )
        self._loaded = True

    def unload(self) -> None:
        self._ratings = EloRatings()
        self._cache.clear()
        self._loaded = False

    def predict(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> float:
        """Return probability for a futures contract."""
        result: float = self.predict_full(
            contract_id,
            metadata,
            **context,
        )["probability"]
        return result

    def predict_full(
        self,
        contract_id: str,
        metadata: ContractMetadata,
        **context: Any,
    ) -> dict[str, Any]:
        """Return full prediction for a futures contract.

        Returns:
            Dict with keys:
                probability: float (0.0-1.0)
                confidence: float (0.0-1.0)
                model_type: "futures_elo_mc"
                n_sims: int
                elo_rating: float (team's current Elo)
                expected_wins: float (for win total contracts)
        """
        if not self._loaded:
            self.load()

        season = metadata.extra.get("season", 2026)
        ctype = metadata.contract_type

        if ctype not in _FUTURES_TYPES:
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "futures_elo_mc",
                "error": f"unsupported contract type: {ctype}",
            }

        # Get or run simulation for this season
        sim_results = self._get_simulation(season)
        if sim_results is None:
            return {
                "probability": 0.5,
                "confidence": 0.0,
                "model_type": "futures_elo_mc",
                "error": "no schedule available for simulation",
            }

        team = metadata.extra.get("team", "")
        try:
            team = normalize_team(team) if team else ""
        except ValueError:
            pass

        elo = self._ratings.get_rating(team) if team else 0.0

        prob: float
        confidence: float
        extra: dict[str, Any] = {}

        if ctype == "super_bowl":
            probs = sim_results.super_bowl_probs
            prob = probs.get(team, 0.0)
            confidence = min(0.7, self._n_sims / 10_000)

        elif ctype in ("afc_championship", "nfc_championship"):
            probs = sim_results.conference_probs
            prob = probs.get(team, 0.0)
            confidence = min(0.7, self._n_sims / 10_000)

        elif ctype == "division":
            probs = sim_results.division_probs
            prob = probs.get(team, 0.0)
            confidence = min(0.75, self._n_sims / 10_000)

        elif ctype == "win_total":
            direction = metadata.extra.get("direction", "over")
            line = metadata.extra.get("line", 8.5)
            if direction == "over":
                prob = sim_results.win_total_over_prob(team, line)
            else:
                prob = sim_results.win_total_under_prob(team, line)
            extra["expected_wins"] = sim_results.mean_wins(team)
            extra["win_distribution"] = sim_results.win_total_distribution(
                team,
            )
            confidence = min(0.8, self._n_sims / 10_000)

        else:
            prob = 0.5
            confidence = 0.0

        # Clamp to avoid extreme odds
        prob = max(0.01, min(0.99, prob))

        return {
            "probability": prob,
            "confidence": confidence,
            "model_type": "futures_elo_mc",
            "n_sims": self._n_sims,
            "elo_rating": elo,
            **extra,
        }

    def get_ratings_snapshot(self) -> dict[str, float]:
        """Return current Elo ratings for all teams."""
        if not self._loaded:
            self.load()
        return self._ratings.snapshot()

    def _get_simulation(self, season: int) -> SimulationResults | None:
        """Get cached simulation results, or run a new simulation."""
        if season in self._cache:
            return self._cache[season]

        schedule = self._fetch_schedule(season)
        if not schedule:
            logger.warning("No schedule found for season %d", season)
            return None

        # Apply regression to mean + offseason adjustments
        sim_ratings = EloRatings(ratings=self._ratings.snapshot())
        sim_ratings.regress_to_mean()

        coaching = self._detect_coaching_changes(season)
        if coaching:
            sim_ratings.apply_offseason_adjustments(
                coaching_changes=coaching,
            )
            logger.info(
                "Applied coaching adjustments for %d teams",
                len(coaching),
            )

        simulator = SeasonSimulator(sim_ratings, schedule)
        results = simulator.simulate(
            n_sims=self._n_sims,
            seed=self._seed,
        )
        self._cache[season] = results

        logger.info(
            "Simulated season %d (%d sims). Top SB: %s",
            season,
            self._n_sims,
            ", ".join(
                f"{t}={p:.1%}"
                for t, p in sorted(
                    results.super_bowl_probs.items(),
                    key=lambda x: x[1],
                    reverse=True,
                )[:5]
            ),
        )
        return results

    def _fetch_game_results(self, season: int) -> list[GameResult]:
        """Fetch completed game results from the database."""
        query = """
        SELECT home_team, away_team, home_score, away_score, game_type
        FROM games
        WHERE season = %s
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
        ORDER BY week;
        """
        rows = self._db.fetch_all(query, (season,))
        results = []
        for row in rows:
            home = str(row[0])
            away = str(row[1])
            try:
                home = normalize_team(home)
                away = normalize_team(away)
            except ValueError:
                continue
            results.append(
                GameResult(
                    home_team=home,
                    away_team=away,
                    home_score=int(row[2]),
                    away_score=int(row[3]),
                    game_type=str(row[4] or "REG"),
                )
            )
        return results

    def _fetch_schedule(self, season: int) -> list[ScheduleGame]:
        """Fetch the schedule for a season from the database."""
        query = """
        SELECT home_team, away_team, week, game_type
        FROM games
        WHERE season = %s
          AND game_type = 'REG'
        ORDER BY week;
        """
        rows = self._db.fetch_all(query, (season,))
        schedule = []
        for row in rows:
            home = str(row[0])
            away = str(row[1])
            try:
                home = normalize_team(home)
                away = normalize_team(away)
            except ValueError:
                continue
            schedule.append(
                ScheduleGame(
                    home_team=home,
                    away_team=away,
                    week=int(row[2]),
                    game_type=str(row[3] or "REG"),
                )
            )
        return schedule

    def _detect_coaching_changes(
        self,
        season: int,
    ) -> dict[str, str]:
        """Detect HC coaching changes between season-1 and season.

        Queries the coaching_staff table for HC changes. Returns a dict
        of team → change type for teams with new head coaches.
        """
        # coaching_staff schema: team, season, week, head_coach, updated_at
        # All rows are HC (ingestion only stores head coaches), no role column.
        query = """
        SELECT cs_new.team
        FROM coaching_staff cs_new
        LEFT JOIN coaching_staff cs_old
            ON cs_new.team = cs_old.team
            AND cs_old.season = %s
            AND cs_old.week IS NULL
        WHERE cs_new.season = %s
          AND cs_new.week IS NULL
          AND (cs_old.head_coach IS NULL
               OR cs_old.head_coach != cs_new.head_coach);
        """
        try:
            rows = self._db.fetch_all(
                query,
                (season - 1, season),
            )
        except Exception:
            logger.debug(
                "Could not query coaching changes for season %d",
                season,
                exc_info=True,
            )
            return {}

        changes: dict[str, str] = {}
        for row in rows:
            team = str(row[0])
            try:
                team = normalize_team(team)
            except ValueError:
                continue
            changes[team] = "new_hc"
        return changes

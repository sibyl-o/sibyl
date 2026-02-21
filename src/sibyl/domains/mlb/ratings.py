"""Elo power ratings for MLB teams.

Computes team strength from historical game results.  Used for win
probability estimation and refit trigger accuracy tracking.

Elo parameters calibrated to MLB:
    - K-factor: 4 (162-game season → small per-game updates)
    - Home field advantage: 24 Elo points (~54% home win rate)
    - Regression to mean: 1/3 toward 1500 at season boundaries
    - No ties, no OT differentiation (baseball always has a winner)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

DEFAULT_RATING = 1500
K_FACTOR = 4
HOME_ADVANTAGE = 24  # ~54% home win rate
SEASON_REGRESSION = 1 / 3


@dataclass
class MLBGameResult:
    """A completed MLB game for Elo computation."""

    home_team: str
    away_team: str
    home_score: int
    away_score: int
    game_type: str = "REG"  # REG, WC, DS, CS, WS


@dataclass
class MLBEloRatings:
    """Elo rating system for MLB teams."""

    ratings: dict[str, float] = field(default_factory=dict)
    _current_season: int | None = field(default=None, repr=False)

    def get_rating(self, team: str) -> float:
        return self.ratings.get(team, DEFAULT_RATING)

    def set_rating(self, team: str, rating: float) -> None:
        self.ratings[team] = rating

    def win_probability(
        self,
        home_team: str,
        away_team: str,
        *,
        home: bool = True,
        neutral: bool = False,
    ) -> float:
        """Predict win probability for home_team."""
        r_home = self.get_rating(home_team)
        r_away = self.get_rating(away_team)
        hfa: float = 0.0 if neutral or not home else HOME_ADVANTAGE
        diff = r_home + hfa - r_away
        result: float = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))
        return result

    def update(self, game: MLBGameResult) -> None:
        """Update ratings after a single game result."""
        r_home = self.get_rating(game.home_team)
        r_away = self.get_rating(game.away_team)

        # Expected score
        diff = r_home + HOME_ADVANTAGE - r_away
        expected_home = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))

        # Actual score — no ties in baseball
        if game.home_score > game.away_score:
            actual_home = 1.0
        else:
            actual_home = 0.0

        # Margin of victory multiplier (run differential)
        mov = abs(game.home_score - game.away_score)
        elo_diff = abs(r_home - r_away)
        mov_mult = math.log(max(mov, 1) + 1) * (2.2 / (elo_diff * 0.001 + 2.2))

        # K-factor — higher for playoff games
        k: float = K_FACTOR
        if game.game_type in ("WC", "DS", "CS", "WS"):
            k = K_FACTOR * 1.2

        # Update
        delta = k * mov_mult * (actual_home - expected_home)
        self.ratings[game.home_team] = r_home + delta
        self.ratings[game.away_team] = r_away - delta

    def regress_to_mean(self) -> None:
        """Regress all ratings toward the mean (call between seasons)."""
        for team in list(self.ratings):
            self.ratings[team] = (
                DEFAULT_RATING * SEASON_REGRESSION
                + self.ratings[team] * (1 - SEASON_REGRESSION)
            )

    def process_season(
        self,
        games: list[MLBGameResult],
        season: int | None = None,
    ) -> None:
        """Process a full season of game results."""
        if season is not None and self._current_season is not None:
            if season > self._current_season:
                self.regress_to_mean()
        self._current_season = season

        for game in games:
            self.update(game)

    def top_teams(self, n: int = 10) -> list[tuple[str, float]]:
        """Return top N teams by rating."""
        return sorted(
            self.ratings.items(),
            key=lambda x: x[1],
            reverse=True,
        )[:n]

    def snapshot(self) -> dict[str, float]:
        """Return a copy of current ratings."""
        return dict(self.ratings)

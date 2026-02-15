"""
Elo power ratings for NFL teams.

Computes team strength from historical game results. Used by the season
simulator to predict game outcomes for futures pricing.

Elo parameters calibrated to NFL:
    - K-factor: 20 (standard for pro sports)
    - Home field advantage: 48 Elo points (~2.8 point spread, ~57% win rate)
    - Regression to mean: 1/3 toward 1500 at season boundaries
    - Margin-of-victory multiplier: sqrt(MOV) * log(abs(elo_diff) + 1)

Usage:
    from sibyl.domains.nfl.futures.ratings import EloRatings

    elo = EloRatings()
    elo.process_season(games_2025)
    print(elo.get_rating("KC"))   # e.g., 1620
    print(elo.win_probability("KC", "BUF", home=True))  # e.g., 0.62
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

# Elo parameters calibrated to NFL historical data
DEFAULT_RATING = 1500
K_FACTOR = 20
HOME_ADVANTAGE = 48         # ~2.8 point spread / ~57% home win rate
SEASON_REGRESSION = 1 / 3   # Regress 1/3 toward mean at season boundary


@dataclass
class GameResult:
    """A completed NFL game for Elo computation."""

    home_team: str
    away_team: str
    home_score: int
    away_score: int
    game_type: str = "REG"   # REG, WC, DIV, CONF, SB


@dataclass
class EloRatings:
    """Elo rating system for NFL teams.

    Tracks ratings across seasons with automatic regression to mean
    at season boundaries.
    """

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
        """Predict win probability for home_team.

        Args:
            home_team: Team playing at home (or first team if neutral).
            away_team: Visiting team.
            home: Whether home_team has home field advantage.
            neutral: If True, no home field advantage (e.g., Super Bowl).

        Returns:
            Probability (0.0-1.0) that home_team wins.
        """
        r_home = self.get_rating(home_team)
        r_away = self.get_rating(away_team)

        hfa: float = 0.0 if neutral or not home else HOME_ADVANTAGE
        diff = r_home + hfa - r_away
        result: float = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))
        return result

    def expected_spread(
        self,
        home_team: str,
        away_team: str,
        *,
        neutral: bool = False,
    ) -> float:
        """Convert Elo difference to expected point spread (home perspective).

        ~25 Elo points ≈ 1 point spread.
        """
        r_home = self.get_rating(home_team)
        r_away = self.get_rating(away_team)
        hfa = 0 if neutral else HOME_ADVANTAGE
        return (r_home + hfa - r_away) / 25.0

    def update(self, game: GameResult) -> None:
        """Update ratings after a single game result."""
        r_home = self.get_rating(game.home_team)
        r_away = self.get_rating(game.away_team)

        # Expected score
        diff = r_home + HOME_ADVANTAGE - r_away
        expected_home = 1.0 / (1.0 + 10.0 ** (-diff / 400.0))

        # Actual score (1 for win, 0.5 for tie, 0 for loss)
        if game.home_score > game.away_score:
            actual_home = 1.0
        elif game.home_score < game.away_score:
            actual_home = 0.0
        else:
            actual_home = 0.5

        # Margin of victory multiplier (rewards blowouts less than close wins)
        mov = abs(game.home_score - game.away_score)
        elo_diff = abs(r_home - r_away)
        mov_mult = math.log(max(mov, 1) + 1) * (2.2 / (elo_diff * 0.001 + 2.2))

        # K-factor adjustment for playoff games
        k: float = K_FACTOR
        if game.game_type in ("WC", "DIV", "CONF", "SB"):
            k = K_FACTOR * 1.2  # Slightly higher weight for playoff games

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
        games: list[GameResult],
        season: int | None = None,
    ) -> None:
        """Process a full season of game results.

        Applies regression to mean if this is a new season.

        Args:
            games: Game results sorted by week/date.
            season: Season year (for detecting new season boundary).
        """
        if season is not None and self._current_season is not None:
            if season > self._current_season:
                self.regress_to_mean()
        self._current_season = season

        for game in games:
            self.update(game)

    def apply_offseason_adjustments(
        self,
        coaching_changes: dict[str, str] | None = None,
    ) -> None:
        """Apply offseason adjustments to ratings.

        Adjustments (applied after regression to mean):
            1. Coaching changes: HC turnover penalizes team Elo
            2. Extreme record regression: teams far from .500 regress extra

        Args:
            coaching_changes: Dict of team → change type.
                "new_hc": New head coach (-30 Elo, ~1.2 point penalty)
                "fired_midseason": HC fired midseason (-15 Elo)
        """
        # 1. Coaching change penalties
        if coaching_changes:
            for team, change_type in coaching_changes.items():
                if team not in self.ratings:
                    continue
                if change_type == "new_hc":
                    # New HC historically costs ~1 win in year 1
                    self.ratings[team] -= 30
                elif change_type == "fired_midseason":
                    self.ratings[team] -= 15

        # 2. Additional regression for extreme records
        # Teams with very high/low ratings regress extra
        # This captures "13-4 team unlikely to repeat at same level"
        for team in list(self.ratings):
            deviation = self.ratings[team] - DEFAULT_RATING
            if abs(deviation) > 150:  # ~6 games above/below .500
                extra_regression = deviation * 0.1
                self.ratings[team] -= extra_regression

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

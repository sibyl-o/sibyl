"""Skill-adjusted expected goals (xG) features for NHL game prediction.

Extends basic xGoals with team/goalie skill adjustments. Raw xG is adjusted
by offensive quality (shooting pct vs league avg), defensive quality (GA vs
xGA), and goaltender save rate above expected (GSAA). All skill metrics are
regressed toward the mean based on sample size to avoid overweighting small
samples.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkillXGoalsConfig:
    """Configuration for skill-adjusted xG feature extraction."""

    windows: tuple[int, ...] = (5, 10, 20)
    league_avg_save_pct: float = 0.907
    league_avg_shooting_pct: float = 0.092
    skill_regression_games: int = 30  # regress to mean over this many games


@dataclass
class SkillAdjustedXG:
    """Result container for a single skill-adjusted xG computation."""

    raw_xg_diff: float
    offensive_skill: float  # team shooting% vs league avg
    defensive_skill: float  # team GA vs xGA (goals against vs expected goals against)
    goalie_skill: float  # GSAA (goals saved above average)
    adjusted_xg_diff: float  # raw + skill adjustments
    confidence: float  # based on sample size


class SkillXGoalsCalculator:
    """Compute skill-adjusted expected goals features from game-level data."""

    def __init__(self, config: SkillXGoalsConfig | None = None) -> None:
        self._config = config or SkillXGoalsConfig()

    def offensive_skill_factor(
        self,
        team_shooting_pct: float,
        n_games: int,
    ) -> float:
        """Shooting pct differential vs league avg, regressed to mean.

        Positive = team shoots better than average.
        """
        if n_games <= 0:
            return 0.0
        raw = team_shooting_pct - self._config.league_avg_shooting_pct
        regression = n_games / (n_games + self._config.skill_regression_games)
        return raw * regression

    def defensive_skill_factor(
        self,
        goals_against: float,
        xga: float,
        n_games: int,
    ) -> float:
        """Defensive quality: (xGA - actual GA) / n_games, regressed.

        Positive = team allows fewer goals than expected (good defense).
        """
        if n_games <= 0:
            return 0.0
        raw = (xga - goals_against) / n_games
        regression = n_games / (n_games + self._config.skill_regression_games)
        return raw * regression

    def goalie_gsaa(
        self,
        saves: int,
        shots_against: int,
        n_games: int,
    ) -> float:
        """Goals Saved Above Average per game, regressed to mean.

        GSAA = (actual saves - expected saves) / n_games.
        Positive = above-average goaltender.
        """
        if n_games <= 0 or shots_against <= 0:
            return 0.0
        expected_saves = shots_against * self._config.league_avg_save_pct
        gsaa_per_game = (saves - expected_saves) / n_games
        regression = n_games / (n_games + self._config.skill_regression_games)
        return gsaa_per_game * regression

    def adjust_xg(
        self,
        raw_xg_diff: float,
        off_skill: float,
        def_skill: float,
        goalie_skill: float,
    ) -> float:
        """Combine raw xG differential with skill adjustments."""
        return raw_xg_diff + off_skill + def_skill + goalie_skill

    def confidence(self, n_games: int) -> float:
        """Sample-size confidence: 1.0 when n_games >= 2 * regression games."""
        if n_games <= 0:
            return 0.0
        return min(1.0, n_games / (2 * self._config.skill_regression_games))

    def extract_features(
        self,
        games_df: pd.DataFrame,
        team: str,
        *,
        target_date: date | None = None,
    ) -> dict[str, float | None]:
        """Extract skill-adjusted xG features for *team* up to *target_date*.

        Expects *games_df* columns: ``team``, ``game_date``,
        ``goals_for``, ``goals_against``, ``shots_for``, ``shots_against``.
        Optional: ``xg_for`` (estimated from shots if absent).

        Returns keys per window *w*: ``skill_xg_diff_{w}``,
        ``off_skill_{w}``, ``def_skill_{w}``, ``goalie_gsaa_{w}``,
        ``skill_confidence_{w}``.
        """
        keys = self._feature_names()
        empty: dict[str, float | None] = {k: None for k in keys}

        if games_df is None or games_df.empty:
            return empty

        df = games_df.copy()
        df["game_date"] = pd.to_datetime(df["game_date"]).dt.date

        if target_date is not None:
            df = df[df["game_date"] < target_date]

        team_df = df[df["team"] == team].sort_values("game_date")
        if team_df.empty:
            return empty

        features: dict[str, float | None] = {}

        has_xg = "xg_for" in team_df.columns

        for w in self._config.windows:
            if len(team_df) < w:
                features[f"skill_xg_diff_{w}"] = None
                features[f"off_skill_{w}"] = None
                features[f"def_skill_{w}"] = None
                features[f"goalie_gsaa_{w}"] = None
                features[f"skill_confidence_{w}"] = None
                continue

            window_df = team_df.tail(w)
            n = len(window_df)

            goals_for = float(window_df["goals_for"].sum())
            goals_against = float(window_df["goals_against"].sum())
            shots_for = float(window_df["shots_for"].sum())
            shots_against = float(window_df["shots_against"].sum())

            # xG: use provided or estimate from shots
            if has_xg:
                xg_for = float(window_df["xg_for"].sum())
            else:
                xg_for = shots_for * self._config.league_avg_shooting_pct

            xga = shots_against * self._config.league_avg_shooting_pct

            # Raw xG differential per game
            raw_xg_diff = (xg_for - xga) / n

            # Offensive skill
            team_sh_pct = goals_for / shots_for if shots_for > 0 else 0.0
            off_skill = self.offensive_skill_factor(team_sh_pct, n)

            # Defensive skill
            def_skill = self.defensive_skill_factor(goals_against, xga, n)

            # Goalie GSAA
            saves = int(shots_against - goals_against)
            goalie_skill = self.goalie_gsaa(saves, int(shots_against), n)

            # Combined
            adjusted = self.adjust_xg(raw_xg_diff, off_skill, def_skill, goalie_skill)
            conf = self.confidence(n)

            features[f"skill_xg_diff_{w}"] = adjusted
            features[f"off_skill_{w}"] = off_skill
            features[f"def_skill_{w}"] = def_skill
            features[f"goalie_gsaa_{w}"] = goalie_skill
            features[f"skill_confidence_{w}"] = conf

        return features

    def _feature_names(self) -> list[str]:
        names: list[str] = []
        for w in self._config.windows:
            names.append(f"skill_xg_diff_{w}")
            names.append(f"off_skill_{w}")
            names.append(f"def_skill_{w}")
            names.append(f"goalie_gsaa_{w}")
            names.append(f"skill_confidence_{w}")
        return names

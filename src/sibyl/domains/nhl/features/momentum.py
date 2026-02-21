"""Momentum feature extractor for NHL game prediction.

Computes recent form indicators: win/loss streaks, goal differentials,
Pythagorean win percentage, and scoring trends.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# Pythagorean exponent for hockey.
_PYTH_EXP = 2.15


def _parse_game_date(game: dict) -> date | None:
    """Safely parse game_date from a game dict to a date object."""
    raw = game.get("game_date")
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    try:
        return pd.Timestamp(raw).date()  # type: ignore[no-any-return]
    except Exception:
        return None


def _linear_slope(values: list[float]) -> float | None:
    """Return the slope of a simple OLS regression of values on [0..n-1].

    Returns None when fewer than 2 values are given.
    """
    n = len(values)
    if n < 2:
        return None
    x_mean = (n - 1) / 2.0
    y_mean = sum(values) / n
    num = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(values))
    den = sum((i - x_mean) ** 2 for i in range(n))
    return num / den if den != 0 else 0.0


class MomentumFeatureExtractor:
    """Extract momentum and recent-form features for an NHL game."""

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract momentum features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical NHL games with columns: season, game_date,
                home_team, away_team, home_score, away_score, game_state.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if games_df is None or games_df.empty:
            return features

        game_date = _parse_game_date(game)
        if game_date is None:
            return features

        season = game.get("season")
        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")

        # Normalise date column
        df = games_df.copy()
        gd_col = "game_date"
        df[gd_col] = pd.to_datetime(df[gd_col]).dt.date

        # Season filter
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        # Completed games before this game
        if "game_state" in df.columns:
            completed = df[
                df["game_state"].str.upper().isin(["FINAL", "OFF"])
                & (df[gd_col] < game_date)
            ]
        else:
            completed = df[df[gd_col] < game_date]

        completed = completed.sort_values(gd_col)

        def _team_games(team: str) -> pd.DataFrame:
            """Return completed games for a team with 'win', 'gf', 'ga' columns."""
            home_mask = completed["home_team"] == team
            away_mask = completed["away_team"] == team
            h = completed[home_mask].copy()
            a = completed[away_mask].copy()
            if not h.empty:
                h = h.assign(
                    win=(h["home_score"] > h["away_score"]),
                    gf=h["home_score"].astype(float),
                    ga=h["away_score"].astype(float),
                )
            if not a.empty:
                a = a.assign(
                    win=(a["away_score"] > a["home_score"]),
                    gf=a["away_score"].astype(float),
                    ga=a["home_score"].astype(float),
                )
            combined = pd.concat([h, a], ignore_index=True)
            if combined.empty:
                return combined
            return combined.sort_values(gd_col)

        def _win_streak(tg: pd.DataFrame) -> float | None:
            """Compute signed win streak. OT losses count as losses."""
            if tg.empty:
                return nan
            streak = 0
            current_result = None
            for win in reversed(tg["win"].tolist()):
                if current_result is None:
                    current_result = bool(win)
                    streak = 1 if win else -1
                elif bool(win) == current_result:
                    streak = streak + 1 if win else streak - 1
                else:
                    break
            return float(streak)

        def _goal_diff(tg: pd.DataFrame, n_games: int) -> float | None:
            subset = tg.tail(n_games)
            if subset.empty:
                return nan
            return float((subset["gf"] - subset["ga"]).sum())

        def _pythagorean(tg: pd.DataFrame) -> float | None:
            if len(tg) < 3:
                return nan
            gf = float(tg["gf"].sum())
            ga = float(tg["ga"].sum())
            if gf <= 0 and ga <= 0:
                return nan
            gf_p = gf ** _PYTH_EXP
            ga_p = ga ** _PYTH_EXP
            denom = gf_p + ga_p
            if denom <= 0:
                return nan
            return float(gf_p / denom)

        def _scoring_trend(tg: pd.DataFrame, n_games: int) -> float | None:
            subset = tg.tail(n_games)
            if len(subset) < 2:
                return nan
            gf_vals = subset["gf"].tolist()
            slope = _linear_slope(gf_vals)
            return float(slope) if slope is not None else nan

        home_games = _team_games(home_team)
        away_games = _team_games(away_team)

        features["home_win_streak"] = _win_streak(home_games)
        features["away_win_streak"] = _win_streak(away_games)

        features["home_goal_diff_7g"] = _goal_diff(home_games, 7)
        features["away_goal_diff_7g"] = _goal_diff(away_games, 7)
        features["home_goal_diff_14g"] = _goal_diff(home_games, 14)
        features["away_goal_diff_14g"] = _goal_diff(away_games, 14)

        features["home_pythagorean_wpct"] = _pythagorean(home_games)
        features["away_pythagorean_wpct"] = _pythagorean(away_games)

        features["home_scoring_trend_7g"] = _scoring_trend(home_games, 7)
        features["away_scoring_trend_7g"] = _scoring_trend(away_games, 7)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_win_streak",
            "away_win_streak",
            "home_goal_diff_7g",
            "away_goal_diff_7g",
            "home_goal_diff_14g",
            "away_goal_diff_14g",
            "home_pythagorean_wpct",
            "away_pythagorean_wpct",
            "home_scoring_trend_7g",
            "away_scoring_trend_7g",
        ]

"""Momentum feature extractor for MLB game prediction.

Computes recent form indicators: win/loss streaks, run differentials,
Pythagorean win percentage, and scoring trends.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# Pythagorean exponent for baseball (Bill James formula).
_PYTH_EXP = 1.83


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
    """Extract momentum and recent-form features for an MLB game."""

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract momentum features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical MLB games with columns: season, game_date,
                home_team, away_team, home_score, away_score, status.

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
        if "status" in df.columns:
            completed = df[
                (df["status"].str.upper() == "FINAL") & (df[gd_col] < game_date)
            ]
        else:
            completed = df[df[gd_col] < game_date]

        completed = completed.sort_values(gd_col)

        def _team_games(team: str) -> pd.DataFrame:
            """Return completed games for a team with 'win', 'rs', 'ra' columns."""
            home_mask = completed["home_team"] == team
            away_mask = completed["away_team"] == team
            h = completed[home_mask].copy()
            a = completed[away_mask].copy()
            if not h.empty:
                h = h.assign(
                    win=(h["home_score"] > h["away_score"]),
                    rs=h["home_score"].astype(float),
                    ra=h["away_score"].astype(float),
                )
            if not a.empty:
                a = a.assign(
                    win=(a["away_score"] > a["home_score"]),
                    rs=a["away_score"].astype(float),
                    ra=a["home_score"].astype(float),
                )
            combined = pd.concat([h, a], ignore_index=True)
            if combined.empty:
                return combined
            return combined.sort_values(gd_col)

        def _win_streak(tg: pd.DataFrame) -> float | None:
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

        def _run_diff(tg: pd.DataFrame, n_games: int) -> float | None:
            subset = tg.tail(n_games)
            if subset.empty:
                return nan
            return float((subset["rs"] - subset["ra"]).sum())

        def _pythagorean(tg: pd.DataFrame) -> tuple[float | None, float | None]:
            if len(tg) < 3:
                return nan, nan
            rs = float(tg["rs"].sum())
            ra = float(tg["ra"].sum())
            if rs <= 0 and ra <= 0:
                return nan, nan
            rs_p = rs ** _PYTH_EXP
            ra_p = ra ** _PYTH_EXP
            denom = rs_p + ra_p
            if denom <= 0:
                return nan, nan
            pyth_wpct = rs_p / denom
            actual_wpct = float(tg["win"].sum()) / len(tg)
            luck = actual_wpct - pyth_wpct
            return pyth_wpct, luck

        def _scoring_trend(tg: pd.DataFrame, n_games: int) -> float | None:
            subset = tg.tail(n_games)
            if len(subset) < 2:
                return nan
            rs_vals = subset["rs"].tolist()
            slope = _linear_slope(rs_vals)
            return float(slope) if slope is not None else nan

        home_games = _team_games(home_team)
        away_games = _team_games(away_team)

        features["home_win_streak"] = _win_streak(home_games)
        features["away_win_streak"] = _win_streak(away_games)

        features["home_run_diff_7g"] = _run_diff(home_games, 7)
        features["away_run_diff_7g"] = _run_diff(away_games, 7)
        features["home_run_diff_14g"] = _run_diff(home_games, 14)
        features["away_run_diff_14g"] = _run_diff(away_games, 14)

        h_pyth, h_luck = _pythagorean(home_games)
        a_pyth, a_luck = _pythagorean(away_games)
        features["home_pythagorean_wpct"] = h_pyth
        features["away_pythagorean_wpct"] = a_pyth
        features["home_pythagorean_luck"] = h_luck
        features["away_pythagorean_luck"] = a_luck

        features["home_scoring_trend_7g"] = _scoring_trend(home_games, 7)
        features["away_scoring_trend_7g"] = _scoring_trend(away_games, 7)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_win_streak",
            "away_win_streak",
            "home_run_diff_7g",
            "away_run_diff_7g",
            "home_run_diff_14g",
            "away_run_diff_14g",
            "home_pythagorean_wpct",
            "away_pythagorean_wpct",
            "home_pythagorean_luck",
            "away_pythagorean_luck",
            "home_scoring_trend_7g",
            "away_scoring_trend_7g",
        ]

"""Rest and fatigue feature extractor for MLB game prediction.

Computes rest days, back-to-back indicators, and schedule density
features for both home and away teams.  Modeled after the NHL
situational extractor's rest/fatigue block.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# Cap rest days to avoid extreme outliers (All-Star break, rainouts).
_REST_CAP = 7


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


class RestExtractor:
    """Extract rest and fatigue features for an MLB game.

    Uses only the ``mlb_games`` table (self-join on team + date),
    so no additional ingestion is required.
    """

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract rest/fatigue features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical MLB games with columns: season, game_date,
                home_team, away_team, home_score, away_score, status.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        game_date = _parse_game_date(game)
        if game_date is None or games_df is None or games_df.empty:
            return features

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        season = game.get("season")

        df = games_df.copy()
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]
        if "game_date" in df.columns:
            df["game_date"] = pd.to_datetime(df["game_date"]).dt.date

        # Only completed games before this date
        if "status" in df.columns:
            completed = df[
                (df["status"].str.upper() == "FINAL")
                & (df["game_date"] < game_date)
            ]
        else:
            completed = df[df["game_date"] < game_date]

        completed = completed.sort_values("game_date")

        def _team_games(team: str) -> pd.DataFrame:
            return completed[
                (completed["home_team"] == team)
                | (completed["away_team"] == team)
            ]

        def _days_rest(team: str) -> float:
            """Days since team's last game, capped at _REST_CAP."""
            tg = _team_games(team)
            if tg.empty:
                return float(_REST_CAP)
            last_date = tg["game_date"].iloc[-1]
            delta = (game_date - last_date).days
            return float(min(delta, _REST_CAP))

        def _games_last_n_days(team: str, n: int) -> float:
            """Number of games played in the last *n* calendar days."""
            tg = _team_games(team)
            if tg.empty:
                return 0.0
            from datetime import timedelta

            cutoff = game_date - timedelta(days=n)
            return float(len(tg[tg["game_date"] >= cutoff]))

        home_rest = _days_rest(home_team)
        away_rest = _days_rest(away_team)

        features["home_days_rest"] = home_rest
        features["away_days_rest"] = away_rest
        features["home_back_to_back"] = 1.0 if home_rest <= 1.0 else 0.0
        features["away_back_to_back"] = 1.0 if away_rest <= 1.0 else 0.0
        features["home_games_last_7d"] = _games_last_n_days(home_team, 7)
        features["away_games_last_7d"] = _games_last_n_days(away_team, 7)
        features["rest_advantage"] = home_rest - away_rest

        # Fatigue flag: either team on 3rd game in 3 days
        home_3in3 = _games_last_n_days(home_team, 3) >= 2  # 2 prior + today = 3
        away_3in3 = _games_last_n_days(away_team, 3) >= 2
        features["fatigue_flag"] = 1.0 if (home_3in3 or away_3in3) else 0.0

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_days_rest",
            "away_days_rest",
            "home_back_to_back",
            "away_back_to_back",
            "home_games_last_7d",
            "away_games_last_7d",
            "rest_advantage",
            "fatigue_flag",
        ]

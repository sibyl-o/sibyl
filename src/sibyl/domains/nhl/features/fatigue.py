"""Fatigue and schedule-density feature extractor for NHL game prediction.

Computes schedule density, weighted fatigue scores, and fatigue flags
for both home and away teams.  Complements the rest/back-to-back features
already in the situational extractor with richer schedule-load signals.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta

import pandas as pd

logger = logging.getLogger(__name__)


class FatigueFeatureExtractor:
    """Extract fatigue and schedule-density features for an NHL game.

    Uses only the ``nhl_games`` table (self-join on team + date),
    so no additional ingestion is required.
    """

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract fatigue features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical NHL games with columns: season, game_date,
                home_team, away_team, home_score, away_score, game_state.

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
        if "game_state" in df.columns:
            completed = df[
                df["game_state"].str.upper().isin(["FINAL", "OFF"])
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

        def _games_last_n_days(team: str, n: int) -> float:
            """Number of games played in the last *n* calendar days."""
            tg = _team_games(team)
            if tg.empty:
                return 0.0
            cutoff = game_date - timedelta(days=n)
            return float(len(tg[tg["game_date"] >= cutoff]))

        def _fatigue_score(team: str) -> float:
            """Weighted recency score: sum of 1/days_since for games in last 7 days.

            More recent games contribute more to fatigue.  A game yesterday
            adds 1.0, two days ago adds 0.5, etc.
            """
            tg = _team_games(team)
            if tg.empty:
                return 0.0
            cutoff = game_date - timedelta(days=7)
            recent = tg[tg["game_date"] >= cutoff]
            if recent.empty:
                return 0.0
            score = 0.0
            for gd in recent["game_date"]:
                days_since = (game_date - gd).days
                if days_since > 0:
                    score += 1.0 / days_since
            return score

        # Game counts
        features["home_games_last_7d"] = _games_last_n_days(home_team, 7)
        features["away_games_last_7d"] = _games_last_n_days(away_team, 7)
        features["home_games_last_14d"] = _games_last_n_days(home_team, 14)
        features["away_games_last_14d"] = _games_last_n_days(away_team, 14)

        # Weighted fatigue scores
        home_fatigue = _fatigue_score(home_team)
        away_fatigue = _fatigue_score(away_team)
        features["home_fatigue_score"] = home_fatigue
        features["away_fatigue_score"] = away_fatigue

        # Positive = home team is more rested (away more fatigued)
        features["fatigue_advantage"] = away_fatigue - home_fatigue

        # Fatigue flag: either team played 3+ games in last 4 days
        home_recent = _games_last_n_days(home_team, 4)
        away_recent = _games_last_n_days(away_team, 4)
        features["fatigue_flag"] = 1.0 if (home_recent >= 3 or away_recent >= 3) else 0.0

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_games_last_7d",
            "away_games_last_7d",
            "home_games_last_14d",
            "away_games_last_14d",
            "home_fatigue_score",
            "away_fatigue_score",
            "fatigue_advantage",
            "fatigue_flag",
        ]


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

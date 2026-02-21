"""Situational feature extractor for NHL game prediction.

Computes game-context features: home ice advantage, rest days, back-to-back
detection, win percentages, schedule progress, and playoff race indicators.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# NHL regular season length.
_SEASON_GAMES = 82

# Maximum rest days (cap to prevent extreme outliers like All-Star break).
_REST_CAP = 7

# Playoff hunt threshold: within this many points of 8th in conference.
_PLAYOFF_HUNT_POINTS = 5


class SituationalFeatureExtractor:
    """Extract situational and schedule-based features for an NHL game."""

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
        standings_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract situational features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical games with columns: season, game_date,
                home_team, away_team, home_score, away_score, game_state.
            standings_df: Optional standings with columns: season, team,
                as_of_date, points, conference, division.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        season = game.get("season")

        # Home ice advantage constant
        features["home_ice_advantage"] = 1.0

        game_date = _parse_game_date(game)
        if game_date is None:
            return features

        # --- Rest days and back-to-back ---
        if games_df is not None and not games_df.empty:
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

            def _rest_days(team: str) -> float:
                """Days since last game for a team, capped at _REST_CAP."""
                mask = (completed["home_team"] == team) | (completed["away_team"] == team)
                team_games = completed[mask]
                if team_games.empty:
                    return float(_REST_CAP)
                last_date = team_games["game_date"].iloc[-1]
                delta = (game_date - last_date).days
                return float(min(delta, _REST_CAP))

            rest_home = _rest_days(home_team)
            rest_away = _rest_days(away_team)
            features["rest_days_home"] = rest_home
            features["rest_days_away"] = rest_away
            features["rest_days_diff"] = rest_home - rest_away
            features["home_back_to_back"] = 1.0 if rest_home == 1.0 else 0.0
            features["away_back_to_back"] = 1.0 if rest_away == 1.0 else 0.0

            # --- Win percentages ---
            def _win_pct(
                team: str, home_only: bool = False, away_only: bool = False,
            ) -> float | None:
                if home_only:
                    mask = completed["home_team"] == team
                    tg = completed[mask]
                    if tg.empty:
                        return nan
                    wins = (tg["home_score"] > tg["away_score"]).sum()
                elif away_only:
                    mask = completed["away_team"] == team
                    tg = completed[mask]
                    if tg.empty:
                        return nan
                    wins = (tg["away_score"] > tg["home_score"]).sum()
                else:
                    home_mask = completed["home_team"] == team
                    away_mask = completed["away_team"] == team
                    h = completed[home_mask]
                    a = completed[away_mask]
                    if h.empty and a.empty:
                        return nan
                    h_wins = (h["home_score"] > h["away_score"]).sum() if not h.empty else 0
                    a_wins = (a["away_score"] > a["home_score"]).sum() if not a.empty else 0
                    tg_len = len(h) + len(a)
                    wins = h_wins + a_wins
                    return float(wins) / tg_len if tg_len > 0 else nan

                return float(wins) / len(tg) if len(tg) > 0 else nan

            features["home_win_pct_season"] = _win_pct(home_team)
            features["away_win_pct_season"] = _win_pct(away_team)
            features["home_home_win_pct"] = _win_pct(home_team, home_only=True)
            features["away_away_win_pct"] = _win_pct(away_team, away_only=True)

            # Games into season (fraction of 82-game schedule completed)
            home_gp = len(
                completed[
                    (completed["home_team"] == home_team)
                    | (completed["away_team"] == home_team)
                ]
            )
            features["games_into_season"] = min(1.0, float(home_gp) / float(_SEASON_GAMES))

        # --- Playoff hunt indicator ---
        if (
            standings_df is not None
            and not standings_df.empty
            and game_date.month in (3, 4)
        ):
            features["is_playoff_hunt"] = self._playoff_hunt(
                game, standings_df, game_date, home_team
            )
        else:
            features["is_playoff_hunt"] = 0.0

        return features

    def _playoff_hunt(
        self,
        game: dict,
        standings_df: pd.DataFrame,
        game_date: date,
        team: str,
    ) -> float:
        """Check if a team is within _PLAYOFF_HUNT_POINTS of 8th place."""
        season = game.get("season")
        df = standings_df.copy()

        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]
        if "as_of_date" in df.columns:
            df["as_of_date"] = pd.to_datetime(df["as_of_date"]).dt.date
            df = df[df["as_of_date"] < game_date]
        if df.empty or "points" not in df.columns:
            return 0.0

        # Get latest standings snapshot
        if "as_of_date" in df.columns:
            latest_date = df["as_of_date"].max()
            df = df[df["as_of_date"] == latest_date]

        # Find team's conference
        from sibyl.domains.nhl.data.fetcher import TEAM_CONFERENCE

        conf = TEAM_CONFERENCE.get(team)
        if not conf or "conference" not in df.columns:
            return 0.0

        conf_df = df[df["conference"] == conf].sort_values("points", ascending=False)
        if conf_df.empty:
            return 0.0

        # 8th place points threshold (top 8 make playoffs)
        if len(conf_df) < 8:
            return 0.0
        eighth_points = float(conf_df.iloc[7]["points"])

        team_row = conf_df[conf_df["team"] == team]
        if team_row.empty:
            return 0.0
        team_points = float(team_row.iloc[0]["points"])

        # Within _PLAYOFF_HUNT_POINTS of 8th place (includes teams above 8th)
        if team_points >= eighth_points - _PLAYOFF_HUNT_POINTS:
            return 1.0
        return 0.0

    def _feature_names(self) -> list[str]:
        return [
            "home_ice_advantage",
            "rest_days_home",
            "rest_days_away",
            "rest_days_diff",
            "home_back_to_back",
            "away_back_to_back",
            "home_win_pct_season",
            "away_win_pct_season",
            "home_home_win_pct",
            "away_away_win_pct",
            "games_into_season",
            "is_playoff_hunt",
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

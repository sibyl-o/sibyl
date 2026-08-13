"""Situational feature extractor for MLB game prediction.

Computes game-context features: home field, day/night, doubleheader status,
interleague play, win percentages, and schedule position features.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# Trade deadline: July 31 each season. Cap days-to-deadline at this value.
_DEADLINE_MONTH = 7
_DEADLINE_DAY = 31
_DEADLINE_CAP_DAYS = 90

# Regex-free league detection: American League and National League teams.
_AL_TEAMS = frozenset(
    {
        "BAL",
        "BOS",
        "NYY",
        "TBR",
        "TOR",
        "CWS",
        "CLE",
        "DET",
        "KCR",
        "MIN",
        "HOU",
        "LAA",
        "OAK",
        "SEA",
        "TEX",
    }
)
_NL_TEAMS = frozenset(
    {
        "ATL",
        "MIA",
        "NYM",
        "PHI",
        "WSN",
        "CHC",
        "CIN",
        "MIL",
        "PIT",
        "STL",
        "ARI",
        "COL",
        "LAD",
        "SDP",
        "SFG",
    }
)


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


class SituationalFeatureExtractor:
    """Extract game-context and schedule-based features for an MLB game."""

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
        standings_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract situational features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date,
                day_night (optional), doubleheader (optional),
                game_number (optional), series_game_number (optional).
            games_df: Historical MLB games with columns: season, game_date,
                home_team, away_team, home_score, away_score, status.
            standings_df: Optional standings with columns: season, team,
                as_of_date, games_back, league.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        # --- Basic constant features ---
        features["home_field"] = 1.0

        day_night = str(game.get("day_night", "")).upper()
        features["day_night"] = 1.0 if day_night == "N" else 0.0 if day_night == "D" else nan

        dh_raw = str(game.get("doubleheader", "")).upper()
        features["is_doubleheader"] = 1.0 if dh_raw in ("Y", "1", "TRUE") else 0.0

        game_number = game.get("game_number", 1)
        try:
            features["game_number"] = float(int(game_number))
        except (TypeError, ValueError):
            features["game_number"] = 1.0

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        h_league = "AL" if home_team in _AL_TEAMS else "NL" if home_team in _NL_TEAMS else None
        a_league = "AL" if away_team in _AL_TEAMS else "NL" if away_team in _NL_TEAMS else None
        if h_league and a_league:
            features["is_interleague"] = 1.0 if h_league != a_league else 0.0

        sgn = game.get("series_game_number")
        try:
            features["games_into_series"] = float(int(sgn)) if sgn is not None else 1.0
        except (TypeError, ValueError):
            features["games_into_series"] = 1.0

        # --- Season calendar features ---
        game_date = _parse_game_date(game)
        if game_date is not None:
            features["is_september"] = 1.0 if game_date.month >= 9 else 0.0

            deadline = date(game_date.year, _DEADLINE_MONTH, _DEADLINE_DAY)
            days_to_dl = (deadline - game_date).days
            days_capped = max(0, min(days_to_dl, _DEADLINE_CAP_DAYS))
            features["days_to_deadline"] = days_capped / float(_DEADLINE_CAP_DAYS)

        # --- Win percentage features (from games_df) ---
        if games_df is not None and not games_df.empty and game_date is not None:
            season = game.get("season")
            features.update(
                self._win_pct_features(game, games_df, season, game_date, home_team, away_team)
            )

        # --- Standings features (games_back) ---
        if standings_df is not None and not standings_df.empty:
            features.update(self._standings_features(game, standings_df))

        return features

    def _win_pct_features(
        self,
        game: dict,
        games_df: pd.DataFrame,
        season: int | None,
        game_date: date,
        home_team: str,
        away_team: str,
    ) -> dict[str, float | None]:
        """Compute win percentage features from completed historical games."""
        nan = float("nan")
        result: dict[str, float | None] = {}

        # Normalise game_date column
        gd_col = "game_date"
        if gd_col not in games_df.columns:
            return result

        df = games_df.copy()
        df[gd_col] = pd.to_datetime(df[gd_col]).dt.date

        # Season filter
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        # Only completed games before this game
        completed = (
            df[(df["status"].str.upper() == "FINAL") & (df[gd_col] < game_date)]
            if "status" in df.columns
            else df[df[gd_col] < game_date]
        )

        def _wpct(team: str, home_only: bool = False, away_only: bool = False) -> float | None:
            if home_only:
                mask = completed["home_team"] == team
                team_games = completed[mask].copy()
                team_games = team_games.assign(
                    win=(team_games["home_score"] > team_games["away_score"])
                )
            elif away_only:
                mask = completed["away_team"] == team
                team_games = completed[mask].copy()
                team_games = team_games.assign(
                    win=(team_games["away_score"] > team_games["home_score"])
                )
            else:
                home_mask = completed["home_team"] == team
                away_mask = completed["away_team"] == team
                h_games = completed[home_mask].copy()
                a_games = completed[away_mask].copy()
                if h_games.empty and a_games.empty:
                    return nan
                h_wins = (
                    (h_games["home_score"] > h_games["away_score"]).sum()
                    if not h_games.empty
                    else 0
                )
                a_wins = (
                    (a_games["away_score"] > a_games["home_score"]).sum()
                    if not a_games.empty
                    else 0
                )
                total = len(h_games) + len(a_games)
                return float(h_wins + a_wins) / total if total > 0 else nan

            if team_games.empty:
                return nan
            n = len(team_games)
            wins = int(team_games["win"].sum())
            return float(wins) / n if n > 0 else nan

        result["home_win_pct_season"] = _wpct(home_team)
        result["away_win_pct_season"] = _wpct(away_team)
        result["home_home_win_pct"] = _wpct(home_team, home_only=True)
        result["away_away_win_pct"] = _wpct(away_team, away_only=True)

        # games_into_season: fraction of 162-game schedule completed
        home_games_played = len(
            completed[(completed["home_team"] == home_team) | (completed["away_team"] == home_team)]
        )
        result["games_into_season"] = min(1.0, float(home_games_played) / 162.0)

        return result

    def _standings_features(
        self, game: dict, standings_df: pd.DataFrame
    ) -> dict[str, float | None]:
        """Extract games_back from standings."""
        nan = float("nan")
        result: dict[str, float | None] = {
            "home_games_back": nan,
            "away_games_back": nan,
        }

        season = game.get("season")
        game_date = _parse_game_date(game)
        home_team = game.get("home_team")
        away_team = game.get("away_team")

        df = standings_df.copy()
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        if "as_of_date" in df.columns and game_date is not None:
            df["as_of_date"] = pd.to_datetime(df["as_of_date"]).dt.date
            df = df[df["as_of_date"] < game_date]
            df = df.sort_values("as_of_date")

        if df.empty or "games_back" not in df.columns:
            return result

        def _latest_gb(team: str | None) -> float | None:
            if not team:
                return nan
            rows = df[df["team"] == team]
            if rows.empty:
                return nan
            return float(rows.iloc[-1]["games_back"])

        result["home_games_back"] = _latest_gb(home_team)
        result["away_games_back"] = _latest_gb(away_team)
        return result

    def _feature_names(self) -> list[str]:
        return [
            "home_field",
            "day_night",
            "is_doubleheader",
            "game_number",
            "is_interleague",
            "games_into_series",
            "home_win_pct_season",
            "away_win_pct_season",
            "home_home_win_pct",
            "away_away_win_pct",
            "games_into_season",
            "is_september",
            "days_to_deadline",
            "home_games_back",
            "away_games_back",
        ]

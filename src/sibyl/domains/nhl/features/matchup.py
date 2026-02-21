"""Matchup feature extractor for NHL game prediction.

Computes head-to-head record, divisional/conference flags, and
division/conference win percentages for both teams.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from sibyl.domains.nhl.data.fetcher import TEAM_CONFERENCE, TEAM_DIVISION

logger = logging.getLogger(__name__)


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


class MatchupFeatureExtractor:
    """Extract matchup-specific features for an NHL game.

    Includes head-to-head record, division/conference alignment,
    and win percentages against divisional and conference opponents.
    """

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract matchup features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical NHL games with columns: season, game_date,
                home_team, away_team, home_score, away_score, game_state.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        season = game.get("season")

        # Division and conference flags
        h_div = TEAM_DIVISION.get(home_team)
        a_div = TEAM_DIVISION.get(away_team)
        h_conf = TEAM_CONFERENCE.get(home_team)
        a_conf = TEAM_CONFERENCE.get(away_team)

        if h_div is not None and a_div is not None:
            features["same_division"] = 1.0 if h_div == a_div else 0.0
        if h_conf is not None and a_conf is not None:
            features["same_conference"] = 1.0 if h_conf == a_conf else 0.0

        if games_df is None or games_df.empty:
            return features

        game_date = _parse_game_date(game)

        df = games_df.copy()
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]
        if game_date is not None and "game_date" in df.columns:
            df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
            df = df[df["game_date"] < game_date]
        if "game_state" in df.columns:
            df = df[df["game_state"].str.upper().isin(["FINAL", "OFF"])]

        # --- Head-to-head ---
        h2h = df[
            ((df["home_team"] == home_team) & (df["away_team"] == away_team))
            | ((df["home_team"] == away_team) & (df["away_team"] == home_team))
        ]
        features["h2h_games_played"] = float(len(h2h))

        if not h2h.empty:
            # Home team wins in H2H (whether they were home or away in that game)
            h_as_home = h2h[h2h["home_team"] == home_team]
            h_as_away = h2h[h2h["away_team"] == home_team]
            h2h_wins = 0
            if not h_as_home.empty:
                h2h_wins += int((h_as_home["home_score"] > h_as_home["away_score"]).sum())
            if not h_as_away.empty:
                h2h_wins += int((h_as_away["away_score"] > h_as_away["home_score"]).sum())
            features["h2h_home_win_pct"] = float(h2h_wins) / len(h2h)
        else:
            features["h2h_home_win_pct"] = nan

        # --- Division and conference win percentages ---
        def _filtered_wpct(
            team: str, opponent_set: set[str] | frozenset[str]
        ) -> float | None:
            """Win percentage for a team against opponents in the given set."""
            home_mask = (df["home_team"] == team) & (df["away_team"].isin(opponent_set))
            away_mask = (df["away_team"] == team) & (df["home_team"].isin(opponent_set))
            h = df[home_mask]
            a = df[away_mask]
            total = len(h) + len(a)
            if total == 0:
                return nan
            wins = 0
            if not h.empty:
                wins += int((h["home_score"] > h["away_score"]).sum())
            if not a.empty:
                wins += int((a["away_score"] > a["home_score"]).sum())
            return float(wins) / total

        # Division opponents (excluding the team itself)
        if h_div is not None:
            home_div_teams = {t for t, d in TEAM_DIVISION.items() if d == h_div and t != home_team}
            features["home_div_win_pct"] = _filtered_wpct(home_team, home_div_teams)
        if a_div is not None:
            away_div_teams = {t for t, d in TEAM_DIVISION.items() if d == a_div and t != away_team}
            features["away_div_win_pct"] = _filtered_wpct(away_team, away_div_teams)

        # Conference opponents (excluding the team itself)
        if h_conf is not None:
            home_conf_teams = {
                t for t, c in TEAM_CONFERENCE.items()
                if c == h_conf and t != home_team
            }
            features["home_conf_win_pct"] = _filtered_wpct(home_team, home_conf_teams)
        if a_conf is not None:
            away_conf_teams = {
                t for t, c in TEAM_CONFERENCE.items()
                if c == a_conf and t != away_team
            }
            features["away_conf_win_pct"] = _filtered_wpct(away_team, away_conf_teams)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "h2h_home_win_pct",
            "h2h_games_played",
            "same_division",
            "same_conference",
            "home_div_win_pct",
            "away_div_win_pct",
            "home_conf_win_pct",
            "away_conf_win_pct",
        ]

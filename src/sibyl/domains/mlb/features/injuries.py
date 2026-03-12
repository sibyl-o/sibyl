"""Injury feature extractor for MLB game prediction.

Computes injured-list counts and starter health flags from roster data.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)


def _is_il(status: str) -> bool:
    """Return True if a roster status string indicates an IL placement."""
    return "IL" in status.upper()


class InjuryFeatureExtractor:
    """Extract injury-load features for an MLB game.

    Reads from mlb_rosters which carries a status column with values such as
    'Active', '10-Day IL', '60-Day IL', 'Paternity List', etc.
    """

    def extract(
        self,
        game: dict,
        rosters_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract injury features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season,
                home_starter_id, away_starter_id.
            rosters_df: MLB rosters with columns: season, team, player_id,
                status.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if rosters_df is None or rosters_df.empty:
            return features

        season = game.get("season")
        home_team = game.get("home_team")
        away_team = game.get("away_team")
        home_sid = game.get("home_starter_id")
        away_sid = game.get("away_starter_id")

        df = rosters_df
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        if "status" not in df.columns:
            return features

        def _il_count(team: str | None) -> float | None:
            if not team:
                return nan
            team_df = df[df["team"] == team]
            if team_df.empty:
                return nan
            return float(team_df["status"].apply(lambda s: _is_il(str(s))).sum())

        def _starter_healthy(player_id: int | None) -> float | None:
            if player_id is None:
                return nan
            row = df[df["player_id"] == player_id]
            if row.empty:
                return nan
            status = str(row.iloc[0]["status"])
            if _is_il(status):
                return 0.0
            if status.upper() == "ACTIVE":
                return 1.0
            return nan  # unknown status

        home_il = _il_count(home_team)
        away_il = _il_count(away_team)
        features["home_il_count"] = home_il
        features["away_il_count"] = away_il

        features["il_count_diff"] = (
            (away_il - home_il)
            if (
                home_il is not None
                and away_il is not None
                and not pd.isna(home_il)
                and not pd.isna(away_il)
            )
            else nan
        )

        features["home_starter_healthy"] = _starter_healthy(home_sid)
        features["away_starter_healthy"] = _starter_healthy(away_sid)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_il_count",
            "away_il_count",
            "home_starter_healthy",
            "away_starter_healthy",
            "il_count_diff",
        ]

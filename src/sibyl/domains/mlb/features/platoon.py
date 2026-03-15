"""Platoon/handedness feature extractor for MLB game prediction.

Computes starter throwing hand and lineup handedness composition to
capture platoon advantage — batters historically perform better
against opposite-hand pitchers.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

# Positions that indicate a pitcher (excluded from lineup composition).
_PITCHER_POSITIONS = {"P", "SP", "RP", "CL"}


class PlatoonFeatureExtractor:
    """Extract platoon-advantage features for an MLB game.

    Uses roster handedness data (``bats`` and ``throws`` columns from
    mlb_rosters) to quantify the lineup vs. starter matchup advantage.

    Switch hitters (``bats='S'``) are counted as having the platoon
    advantage against both LHP and RHP.
    """

    def extract(
        self,
        game: dict,
        rosters_df: pd.DataFrame | None,
        game_batting_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract platoon features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season,
                home_starter_id, away_starter_id.
            rosters_df: MLB rosters with columns: season, team, player_id,
                full_name, position, bats, throws, status.
            game_batting_df: Optional DataFrame from mlb_game_batting. If
                provided, restricts lineup composition to players who appeared
                in recent games rather than the full active roster.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if rosters_df is None or rosters_df.empty:
            return features

        season = game.get("season")
        home_team = game.get("home_team")
        _away_team = game.get("away_team")  # noqa: F841
        home_sid = game.get("home_starter_id")
        away_sid = game.get("away_starter_id")

        # Filter to the relevant season
        df = rosters_df
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        # --- Starter throwing hand ---
        def _starter_throws(player_id: int | None) -> float | None:
            if player_id is None:
                return nan
            # Try exact (season, player_id) match first
            row = df[df["player_id"] == player_id]
            if row.empty:
                # Fallback: search all seasons (traded mid-season)
                row = rosters_df[rosters_df["player_id"] == player_id]
            if row.empty:
                return nan
            throws = row.iloc[0].get("throws")
            if throws is None or (isinstance(throws, float) and pd.isna(throws)):
                return nan
            throws = str(throws).upper()
            if throws == "R":
                return 1.0
            if throws == "L":
                return 0.0
            return nan

        features["home_starter_throws"] = _starter_throws(home_sid)
        features["away_starter_throws"] = _starter_throws(away_sid)

        # --- Home lineup LHB percentage ---
        def _lineup_lhb_pct(team: str | None) -> float | None:
            if not team:
                return nan

            if "bats" not in df.columns:
                return nan

            # Base pool: active non-pitchers on the team
            team_df = df[(df["team"] == team)]
            if "status" in team_df.columns:
                team_df = team_df[team_df["status"].str.upper().fillna("") == "ACTIVE"]
            if "position" in team_df.columns:
                team_df = team_df[
                    ~team_df["position"].str.upper().fillna("").isin(_PITCHER_POSITIONS)
                ]

            # If game_batting_df is provided, restrict to players who batted
            # for this team (filter by team to exclude opposing team players)
            if game_batting_df is not None and not game_batting_df.empty:
                if "player_id" in game_batting_df.columns:
                    team_batting = game_batting_df
                    if "team" in game_batting_df.columns:
                        team_batting = game_batting_df[game_batting_df["team"] == team]
                    batting_ids = set(team_batting["player_id"].unique())
                    team_df = team_df[team_df["player_id"].isin(batting_ids)]

            if team_df.empty:
                return nan

            bats_col = team_df["bats"].fillna("").str.upper()
            n_lhb = int(((bats_col == "L") | (bats_col == "S")).sum())
            total = len(team_df)
            if total == 0:
                return nan
            return float(n_lhb / total)

        home_lhb = _lineup_lhb_pct(home_team)
        features["home_lineup_lhb_pct"] = home_lhb

        # --- Platoon advantage ---
        # Fraction of home batters with opposite-hand advantage vs away starter,
        # centered at 0.5.
        away_throws_val = features["away_starter_throws"]
        if (
            home_lhb is not None
            and not pd.isna(home_lhb)
            and away_throws_val is not None
            and not pd.isna(away_throws_val)
        ):
            if away_throws_val == 1.0:
                # Away starter is RHP → LHB have advantage
                opposite_pct = home_lhb
            else:
                # Away starter is LHP → RHB have advantage
                opposite_pct = 1.0 - home_lhb
            features["platoon_advantage"] = opposite_pct - 0.5
        else:
            features["platoon_advantage"] = nan

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_starter_throws",
            "away_starter_throws",
            "home_lineup_lhb_pct",
            "platoon_advantage",
        ]

"""Goaltending feature extractor for NHL game prediction.

Computes starter and backup goalie statistics for both home and away teams.
GSAA (Goals Saved Above Average) uses the league-average save percentage
of 0.906 as baseline.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

# League-average save percentage used for GSAA calculation.
_LEAGUE_AVG_SV_PCT = 0.906


class GoaltendingFeatureExtractor:
    """Extract goaltending features for an NHL game.

    All features use season-to-date goalie stats available *before* the
    game is played.  When a starter is not identified in the game dict,
    falls back to the team's goalie with the most games started.
    """

    def extract(
        self,
        game: dict,
        goalie_df: pd.DataFrame | None,
        games_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract goaltending features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season,
                home_starter_id (optional), away_starter_id (optional).
            goalie_df: Goalie stats with columns: season, player_id, team,
                games_played, games_started, wins, losses, ot_losses,
                save_pct, gaa, shutouts, saves, shots_against,
                goals_against, toi.
            games_df: Historical games (reserved for future use).

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if goalie_df is None or goalie_df.empty:
            return features

        season = game.get("season")
        home_team = game.get("home_team")
        away_team = game.get("away_team")
        home_sid = game.get("home_starter_id")
        away_sid = game.get("away_starter_id")

        # Filter to the relevant season
        season_df = (
            goalie_df[goalie_df["season"] == season]
            if season is not None and "season" in goalie_df.columns
            else goalie_df
        )

        def _resolve_starter(
            player_id: int | None, team: str | None
        ) -> pd.Series | None:
            """Find the goalie row for the given starter, or fall back to the
            team's most-started goalie."""
            if player_id is not None:
                row = season_df[season_df["player_id"] == player_id]
                if not row.empty:
                    return row.iloc[0]
            # Fallback: highest games_started for the team
            if not team:
                return None
            team_goalies = season_df[season_df["team"] == team]
            if team_goalies.empty:
                return None
            if "games_started" not in team_goalies.columns:
                return team_goalies.iloc[0]
            team_goalies = team_goalies.sort_values(
                "games_started", ascending=False, na_position="last"
            )
            return team_goalies.iloc[0]

        def _goalie_stats(row: pd.Series | None) -> dict[str, float | None]:
            """Extract individual goalie features from a stats row."""
            if row is None:
                return {
                    "sv_pct": nan,
                    "gaa": nan,
                    "gsaa": nan,
                    "shutouts": nan,
                    "games_started": nan,
                }
            sv_pct = (
                float(row["save_pct"])
                if "save_pct" in row.index and not pd.isna(row.get("save_pct"))
                else nan
            )
            gaa = (
                float(row["gaa"])
                if "gaa" in row.index and not pd.isna(row.get("gaa"))
                else nan
            )
            shutouts = (
                float(row["shutouts"])
                if "shutouts" in row.index and not pd.isna(row.get("shutouts"))
                else nan
            )
            gs = (
                float(row["games_started"])
                if "games_started" in row.index
                and not pd.isna(row.get("games_started"))
                else nan
            )

            # GSAA = saves - (shots_against * league_avg_sv_pct)
            saves_val = row.get("saves")
            sa_val = row.get("shots_against")
            if (
                saves_val is not None
                and sa_val is not None
                and not pd.isna(saves_val)
                and not pd.isna(sa_val)
            ):
                gsaa = float(saves_val) - (float(sa_val) * _LEAGUE_AVG_SV_PCT)
            else:
                gsaa = nan

            return {
                "sv_pct": sv_pct,
                "gaa": gaa,
                "gsaa": gsaa,
                "shutouts": shutouts,
                "games_started": gs,
            }

        def _backup_gaa(team: str | None, starter_id: int | None) -> float | None:
            """Find the backup goalie's GAA (the next-most-started goalie)."""
            if not team:
                return nan
            team_goalies = season_df[season_df["team"] == team]
            if team_goalies.empty:
                return nan
            if "games_started" in team_goalies.columns:
                team_goalies = team_goalies.sort_values(
                    "games_started", ascending=False, na_position="last"
                )
            # Exclude the starter
            if starter_id is not None:
                backups = team_goalies[team_goalies["player_id"] != starter_id]
            else:
                # If no starter identified, the "backup" is the second entry
                backups = team_goalies.iloc[1:] if len(team_goalies) > 1 else pd.DataFrame()
            if backups.empty:
                return nan
            backup_row = backups.iloc[0]
            gaa_val = backup_row.get("gaa")
            if gaa_val is not None and not pd.isna(gaa_val):
                return float(gaa_val)
            return nan

        home_row = _resolve_starter(home_sid, home_team)
        away_row = _resolve_starter(away_sid, away_team)
        home_s = _goalie_stats(home_row)
        away_s = _goalie_stats(away_row)

        # Resolved starter IDs for backup exclusion
        def _resolve_id(row, fallback):
            if row is not None and "player_id" in row.index:
                return int(row["player_id"])
            return fallback

        home_resolved_id = _resolve_id(home_row, home_sid)
        away_resolved_id = _resolve_id(away_row, away_sid)

        features["home_starter_sv_pct"] = home_s["sv_pct"]
        features["home_starter_gaa"] = home_s["gaa"]
        features["home_starter_gsaa"] = home_s["gsaa"]
        features["home_starter_shutouts"] = home_s["shutouts"]
        features["home_starter_games_started"] = home_s["games_started"]

        features["away_starter_sv_pct"] = away_s["sv_pct"]
        features["away_starter_gaa"] = away_s["gaa"]
        features["away_starter_gsaa"] = away_s["gsaa"]
        features["away_starter_shutouts"] = away_s["shutouts"]
        features["away_starter_games_started"] = away_s["games_started"]

        # Diff features (home advantage: higher SV%, lower GAA is better)
        h_sv = home_s["sv_pct"]
        a_sv = away_s["sv_pct"]
        features["starter_sv_pct_diff"] = (
            (h_sv - a_sv)
            if (not pd.isna(h_sv) and not pd.isna(a_sv))
            else nan
        )

        h_gaa = home_s["gaa"]
        a_gaa = away_s["gaa"]
        features["starter_gaa_diff"] = (
            (a_gaa - h_gaa)
            if (not pd.isna(h_gaa) and not pd.isna(a_gaa))
            else nan
        )

        h_gsaa = home_s["gsaa"]
        a_gsaa = away_s["gsaa"]
        features["starter_gsaa_diff"] = (
            (h_gsaa - a_gsaa)
            if (not pd.isna(h_gsaa) and not pd.isna(a_gsaa))
            else nan
        )

        features["home_backup_gaa"] = _backup_gaa(home_team, home_resolved_id)
        features["away_backup_gaa"] = _backup_gaa(away_team, away_resolved_id)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_starter_sv_pct",
            "home_starter_gaa",
            "home_starter_gsaa",
            "home_starter_shutouts",
            "home_starter_games_started",
            "away_starter_sv_pct",
            "away_starter_gaa",
            "away_starter_gsaa",
            "away_starter_shutouts",
            "away_starter_games_started",
            "starter_sv_pct_diff",
            "starter_gaa_diff",
            "starter_gsaa_diff",
            "home_backup_gaa",
            "away_backup_gaa",
        ]

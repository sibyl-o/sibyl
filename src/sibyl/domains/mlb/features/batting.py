"""Batting feature extractor for MLB game prediction.

Computes team-level aggregate batting statistics for both home and away
teams. Statcast xwOBA features are optional.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

# Minimum plate appearances to include a batter in team aggregates.
_MIN_PA = 50


class BattingFeatureExtractor:
    """Extract batting-based features for an MLB game.

    All features are season-to-date aggregates weighted by plate appearances
    so high-volume hitters have proportional influence.
    """

    def extract(
        self,
        game: dict,
        batting_df: pd.DataFrame,
        statcast_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract batting features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season.
            batting_df: MLB batting stats with columns: player_id, team,
                season, pa, ab, hits, hr, bb, so, avg, obp, slg, ops.
            statcast_df: Optional Statcast data with columns: player_id,
                season, xwoba.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if batting_df is None or batting_df.empty:
            return features

        season = game.get("season")
        home_team = game.get("home_team")
        away_team = game.get("away_team")

        season_df = batting_df[batting_df["season"] == season] if season is not None else batting_df

        def _team_stats(team: str | None) -> dict[str, float | None]:
            if not team:
                return {
                    k: nan
                    for k in (
                        "ops",
                        "slg",
                        "obp",
                        "avg",
                        "hr_rate",
                        "bb_rate",
                        "so_rate",
                        "iso",
                    )
                }
            df = season_df[season_df["team"] == team]
            df = df[df["pa"].fillna(0) >= _MIN_PA]
            if df.empty:
                return {
                    k: nan
                    for k in (
                        "ops",
                        "slg",
                        "obp",
                        "avg",
                        "hr_rate",
                        "bb_rate",
                        "so_rate",
                        "iso",
                    )
                }

            total_pa = float(df["pa"].sum())
            total_ab = float(df["ab"].sum()) if "ab" in df.columns else 0.0

            def _wa(col: str) -> float | None:
                """PA-weighted average of a rate stat column."""
                if col not in df.columns:
                    return nan
                valid = df.dropna(subset=[col, "pa"])
                if valid.empty:
                    return nan
                tp = float(valid["pa"].sum())
                if tp <= 0:
                    return nan
                return float((valid[col] * valid["pa"]).sum() / tp)

            slg = _wa("slg")
            avg = _wa("avg")
            iso = (
                (slg - avg)
                if (slg is not None and avg is not None and not pd.isna(slg) and not pd.isna(avg))
                else nan
            )

            # HR rate: total HRs / total ABs
            hr_rate: float | None = nan
            if "hr" in df.columns and total_ab > 0:
                hr_rate = float(df["hr"].fillna(0).sum()) / total_ab

            # BB rate: total BBs / total PAs
            bb_rate: float | None = nan
            if "bb" in df.columns and total_pa > 0:
                bb_rate = float(df["bb"].fillna(0).sum()) / total_pa

            # SO rate: total SOs / total PAs
            so_rate: float | None = nan
            if "so" in df.columns and total_pa > 0:
                so_rate = float(df["so"].fillna(0).sum()) / total_pa

            return {
                "ops": _wa("ops"),
                "slg": slg,
                "obp": _wa("obp"),
                "avg": avg,
                "hr_rate": hr_rate,
                "bb_rate": bb_rate,
                "so_rate": so_rate,
                "iso": iso,
            }

        home_b = _team_stats(home_team)
        away_b = _team_stats(away_team)

        features["home_team_ops"] = home_b["ops"]
        features["away_team_ops"] = away_b["ops"]
        features["home_team_slg"] = home_b["slg"]
        features["away_team_slg"] = away_b["slg"]
        features["home_team_obp"] = home_b["obp"]
        features["away_team_obp"] = away_b["obp"]
        features["home_team_avg"] = home_b["avg"]
        features["away_team_avg"] = away_b["avg"]
        features["home_team_hr_rate"] = home_b["hr_rate"]
        features["away_team_hr_rate"] = away_b["hr_rate"]
        features["home_team_bb_rate"] = home_b["bb_rate"]
        features["away_team_bb_rate"] = away_b["bb_rate"]
        features["home_team_so_rate"] = home_b["so_rate"]
        features["away_team_so_rate"] = away_b["so_rate"]
        features["home_team_iso"] = home_b["iso"]
        features["away_team_iso"] = away_b["iso"]

        h_ops = home_b["ops"]
        a_ops = away_b["ops"]
        features["ops_diff"] = (
            (h_ops - a_ops)
            if (
                h_ops is not None
                and a_ops is not None
                and not pd.isna(h_ops)
                and not pd.isna(a_ops)
            )
            else nan
        )

        h_iso = home_b["iso"]
        a_iso = away_b["iso"]
        features["iso_diff"] = (
            (h_iso - a_iso)
            if (
                h_iso is not None
                and a_iso is not None
                and not pd.isna(h_iso)
                and not pd.isna(a_iso)
            )
            else nan
        )

        # --- Statcast xwOBA (optional) ---
        def _team_xwoba(team: str | None) -> float | None:
            if team is None or statcast_df is None or statcast_df.empty:
                return nan
            s_season = (
                statcast_df[statcast_df["season"] == season] if season is not None else statcast_df
            )
            # Match batters on the roster to get team aggregate
            team_players = season_df[season_df["team"] == team]["player_id"].unique()
            sc = s_season[s_season["player_id"].isin(team_players)]
            sc = sc.dropna(subset=["xwoba"])
            if sc.empty:
                return nan
            # Simple mean (no PA weights — statcast doesn't always carry PA)
            return float(sc["xwoba"].mean())

        features["home_team_xwoba"] = _team_xwoba(home_team)
        features["away_team_xwoba"] = _team_xwoba(away_team)

        # --- Team-level Statcast quality-of-contact (optional) ---
        def _team_statcast_col(team: str | None, col: str) -> float | None:
            """Mean of a statcast column for batters on a team."""
            if team is None or statcast_df is None or statcast_df.empty:
                return nan
            s_season = (
                statcast_df[statcast_df["season"] == season] if season is not None else statcast_df
            )
            team_players = season_df[season_df["team"] == team]["player_id"].unique()
            sc = s_season[s_season["player_id"].isin(team_players)]
            sc = sc.dropna(subset=[col])
            if sc.empty:
                return nan
            return float(sc[col].mean())

        features["home_barrel_pct"] = _team_statcast_col(home_team, "barrel_pct")
        features["away_barrel_pct"] = _team_statcast_col(away_team, "barrel_pct")
        features["home_hard_hit_pct"] = _team_statcast_col(home_team, "hard_hit_pct")
        features["away_hard_hit_pct"] = _team_statcast_col(away_team, "hard_hit_pct")
        features["home_avg_exit_velo"] = _team_statcast_col(home_team, "exit_velocity_avg")
        features["away_avg_exit_velo"] = _team_statcast_col(away_team, "exit_velocity_avg")

        # xwOBA diff = xwOBA - actual wOBA/OPS proxy (over/underperformance)
        h_xwoba = features["home_team_xwoba"]
        h_obp = features["home_team_obp"]
        features["home_xwoba_diff"] = (
            (h_xwoba - h_obp)
            if (
                h_xwoba is not None
                and h_obp is not None
                and not pd.isna(h_xwoba)
                and not pd.isna(h_obp)
            )
            else nan
        )
        a_xwoba = features["away_team_xwoba"]
        a_obp = features["away_team_obp"]
        features["away_xwoba_diff"] = (
            (a_xwoba - a_obp)
            if (
                a_xwoba is not None
                and a_obp is not None
                and not pd.isna(a_xwoba)
                and not pd.isna(a_obp)
            )
            else nan
        )

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_team_ops",
            "away_team_ops",
            "home_team_slg",
            "away_team_slg",
            "home_team_obp",
            "away_team_obp",
            "home_team_avg",
            "away_team_avg",
            "home_team_hr_rate",
            "away_team_hr_rate",
            "home_team_bb_rate",
            "away_team_bb_rate",
            "home_team_so_rate",
            "away_team_so_rate",
            "home_team_iso",
            "away_team_iso",
            "ops_diff",
            "iso_diff",
            "home_team_xwoba",
            "away_team_xwoba",
            "home_barrel_pct",
            "away_barrel_pct",
            "home_hard_hit_pct",
            "away_hard_hit_pct",
            "home_avg_exit_velo",
            "away_avg_exit_velo",
            "home_xwoba_diff",
            "away_xwoba_diff",
        ]

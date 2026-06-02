"""Pitching feature extractor for MLB game prediction.

Computes starter and bullpen statistics for both home and away teams,
optionally augmented with Statcast whiff-rate data.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

# Minimum games started to be classified as a starter (for bullpen exclusion).
_GS_THRESHOLD = 5


def _weighted_era(pitching_df: pd.DataFrame) -> float | None:
    """Compute IP-weighted ERA from a filtered pitcher DataFrame.

    Args:
        pitching_df: DataFrame with columns era, ip (already filtered to the
            desired set of pitchers).

    Returns:
        Weighted ERA or None if no data.
    """
    df = pitching_df.dropna(subset=["era", "ip"])
    df = df[df["ip"] > 0]
    if df.empty:
        return None
    total_ip = float(df["ip"].sum())
    if total_ip <= 0:
        return None
    return float((df["era"] * df["ip"]).sum() / total_ip)


class PitchingFeatureExtractor:
    """Extract pitching-based features for an MLB game.

    All features use data available *before* the game is played (season
    cumulative stats). Statcast features are optional — they return NaN
    when the DataFrame is not provided.
    """

    def extract(
        self,
        game: dict,
        pitching_df: pd.DataFrame,
        statcast_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract pitching features for a game.

        Args:
            game: Dict with keys: home_team, away_team, home_starter_id,
                away_starter_id, season.
            pitching_df: MLB pitching stats with columns: player_id, team,
                era, whip, k9, bb9, fip, ip, gs, season.
            statcast_df: Optional Statcast data with columns: player_id,
                season, whiff_pct.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if pitching_df is None or pitching_df.empty:
            return features

        season = game.get("season")
        home_team = game.get("home_team")
        away_team = game.get("away_team")
        home_sid = game.get("home_starter_id")
        away_sid = game.get("away_starter_id")

        # Filter to the relevant season.
        # Note: mlb_pitching_stats is season-cumulative (no game_date column),
        # so per-game date filtering is not possible — only season filtering.
        season_df = (
            pitching_df[pitching_df["season"] == season] if season is not None else pitching_df
        )

        # --- Starter features ---
        def _starter_stats(player_id: int | None) -> dict[str, float | None]:
            if player_id is None:
                return {k: nan for k in ("era", "whip", "k9", "bb9", "fip", "ip_per_start")}
            row = season_df[season_df["player_id"] == player_id]
            if row.empty:
                return {k: nan for k in ("era", "whip", "k9", "bb9", "fip", "ip_per_start")}
            r = row.iloc[0]

            def _safe_float(value: object) -> float:
                try:
                    if value is None or pd.isna(value):  # type: ignore[arg-type]
                        return nan
                    return float(value)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    return nan

            gs = _safe_float(r.get("gs", 0))
            if pd.isna(gs):
                gs = 0.0
            ip = _safe_float(r.get("ip"))
            ip_per_start = (ip / gs) if gs > 0 and not pd.isna(ip) else nan
            return {
                "era": _safe_float(r.get("era")),
                "whip": _safe_float(r.get("whip")),
                "k9": _safe_float(r.get("k9")),
                "bb9": _safe_float(r.get("bb9")),
                "fip": _safe_float(r.get("fip")),
                "ip_per_start": ip_per_start,
            }

        home_s = _starter_stats(home_sid)
        away_s = _starter_stats(away_sid)

        features["home_starter_era"] = home_s["era"]
        features["away_starter_era"] = away_s["era"]
        features["home_starter_whip"] = home_s["whip"]
        features["away_starter_whip"] = away_s["whip"]
        features["home_starter_k9"] = home_s["k9"]
        features["away_starter_k9"] = away_s["k9"]
        features["home_starter_bb9"] = home_s["bb9"]
        features["away_starter_bb9"] = away_s["bb9"]
        features["home_starter_fip"] = home_s["fip"]
        features["away_starter_fip"] = away_s["fip"]
        features["home_starter_ip_per_start"] = home_s["ip_per_start"]
        features["away_starter_ip_per_start"] = away_s["ip_per_start"]

        # --- Diff features ---
        h_era = home_s["era"]
        a_era = away_s["era"]
        features["starter_era_diff"] = (
            (a_era - h_era)
            if (
                h_era is not None
                and a_era is not None
                and not pd.isna(h_era)
                and not pd.isna(a_era)
            )
            else nan
        )

        h_fip = home_s["fip"]
        a_fip = away_s["fip"]
        features["starter_fip_diff"] = (
            (a_fip - h_fip)
            if (
                h_fip is not None
                and a_fip is not None
                and not pd.isna(h_fip)
                and not pd.isna(a_fip)
            )
            else nan
        )

        h_k9 = home_s["k9"]
        a_k9 = away_s["k9"]
        features["starter_k9_diff"] = (
            (h_k9 - a_k9)
            if (h_k9 is not None and a_k9 is not None and not pd.isna(h_k9) and not pd.isna(a_k9))
            else nan
        )

        # --- Bullpen features ---
        def _bullpen_era(team: str | None) -> float | None:
            if not team:
                return None
            team_df = season_df[season_df["team"] == team]
            # Exclude starters (gs > threshold)
            bullpen_df = team_df[team_df["gs"].fillna(0) <= _GS_THRESHOLD]
            return _weighted_era(bullpen_df)

        home_bp = _bullpen_era(home_team)
        away_bp = _bullpen_era(away_team)
        features["home_bullpen_era"] = home_bp if home_bp is not None else nan
        features["away_bullpen_era"] = away_bp if away_bp is not None else nan
        features["bullpen_era_diff"] = (
            (away_bp - home_bp) if (home_bp is not None and away_bp is not None) else nan
        )

        # --- Statcast whiff rate (optional) ---
        def _whiff(player_id: int | None) -> float | None:
            if player_id is None or statcast_df is None or statcast_df.empty:
                return nan
            s_season = (
                statcast_df[statcast_df["season"] == season] if season is not None else statcast_df
            )
            row = s_season[s_season["player_id"] == player_id]
            if row.empty or pd.isna(row.iloc[0].get("whiff_pct", float("nan"))):
                return nan
            return float(row.iloc[0]["whiff_pct"])

        features["home_starter_whiff_pct"] = _whiff(home_sid)
        features["away_starter_whiff_pct"] = _whiff(away_sid)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_starter_era",
            "away_starter_era",
            "home_starter_whip",
            "away_starter_whip",
            "home_starter_k9",
            "away_starter_k9",
            "home_starter_bb9",
            "away_starter_bb9",
            "home_starter_fip",
            "away_starter_fip",
            "home_starter_ip_per_start",
            "away_starter_ip_per_start",
            "starter_era_diff",
            "starter_fip_diff",
            "starter_k9_diff",
            "home_bullpen_era",
            "away_bullpen_era",
            "bullpen_era_diff",
            "home_starter_whiff_pct",
            "away_starter_whiff_pct",
        ]

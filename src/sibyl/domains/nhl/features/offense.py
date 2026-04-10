"""Offense feature extractor for NHL game prediction.

Computes team-level offensive statistics: goals for, power play, shots,
and shooting percentage for both home and away teams.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)

# Approximate power-play opportunities per game (league average).
_PP_OPPS_PER_GAME = 3.5  # NHL average ~3.0-3.5 PP opportunities per game


class OffenseFeatureExtractor:
    """Extract offensive features for an NHL game.

    All features use season-to-date stats available *before* the game
    is played. Goals-for and shots come from games_df; PP goals come
    from skater_df aggregated by team.
    """

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
        skater_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract offensive features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical games with columns: season, game_date,
                home_team, away_team, home_score, away_score, home_shots,
                away_shots, game_state.
            skater_df: Skater stats with columns: season, team, player_id,
                goals, pp_goals, shots, games_played.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        season = game.get("season")
        game_date = game.get("game_date")

        # --- Goals for per game and shots from games_df ---
        if games_df is not None and not games_df.empty:
            df = games_df.copy()
            if season is not None and "season" in df.columns:
                df = df[df["season"] == season]
            # Normalise date column
            if game_date is not None and "game_date" in df.columns:
                df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
                if df.empty:
                    return features
                same_type = isinstance(game_date, type(df["game_date"].iloc[0]))
                gd = game_date if same_type else pd.Timestamp(game_date).date()
                df = df[df["game_date"] < gd]
            # Only completed games
            if "game_state" in df.columns:
                df = df[df["game_state"].str.upper().isin(["FINAL", "OFF"])]

            def _team_gf(team: str) -> tuple[float, float]:
                """Return (gf_per_game, shots_per_game) for a team."""
                home_mask = df["home_team"] == team
                away_mask = df["away_team"] == team
                h = df[home_mask]
                a = df[away_mask]
                total_games = len(h) + len(a)
                if total_games == 0:
                    return nan, nan

                # Goals for
                gf = 0.0
                if not h.empty and "home_score" in h.columns:
                    gf += float(h["home_score"].fillna(0).sum())
                if not a.empty and "away_score" in a.columns:
                    gf += float(a["away_score"].fillna(0).sum())
                gf_pg = gf / total_games

                # Shots per game
                shots = 0.0
                has_shots = False
                if not h.empty and "home_shots" in h.columns:
                    shots += float(h["home_shots"].fillna(0).sum())
                    has_shots = True
                if not a.empty and "away_shots" in a.columns:
                    shots += float(a["away_shots"].fillna(0).sum())
                    has_shots = True
                shots_pg = (shots / total_games) if has_shots else nan

                return gf_pg, shots_pg

            h_gf, h_shots = _team_gf(home_team)
            a_gf, a_shots = _team_gf(away_team)

            features["home_gf_per_game"] = h_gf
            features["away_gf_per_game"] = a_gf
            features["home_shots_per_game"] = h_shots
            features["away_shots_per_game"] = a_shots

            # Shooting percentage: GF / shots
            if not pd.isna(h_gf) and not pd.isna(h_shots) and h_shots > 0:
                features["home_shooting_pct"] = h_gf / h_shots
            if not pd.isna(a_gf) and not pd.isna(a_shots) and a_shots > 0:
                features["away_shooting_pct"] = a_gf / a_shots

            # GF diff
            if not pd.isna(h_gf) and not pd.isna(a_gf):
                features["gf_per_game_diff"] = h_gf - a_gf

        # --- Power play from skater_df ---
        if skater_df is not None and not skater_df.empty:
            sk = skater_df.copy()
            if season is not None and "season" in sk.columns:
                sk = sk[sk["season"] == season]

            def _pp_stats(team: str) -> tuple[float, float]:
                """Return (pp_pct, pp_goals_per_game) for a team.

                Uses season-cumulative skater stats, not per-game data.
                This means PP% reflects full-season performance up to the
                current date, not recent form.  For recency weighting,
                a rolling window over game-level PP data would be needed.
                """
                team_sk = sk[sk["team"] == team]
                if team_sk.empty:
                    return nan, nan
                has_pp = "pp_goals" in team_sk.columns
                pp_goals = float(team_sk["pp_goals"].fillna(0).sum()) if has_pp else nan
                if pd.isna(pp_goals):
                    return nan, nan

                # Estimate games played from max individual games_played
                has_gp = "games_played" in team_sk.columns
                gp = float(team_sk["games_played"].max()) if has_gp else nan
                if pd.isna(gp) or gp <= 0:
                    return nan, nan

                pp_goals_pg = pp_goals / gp
                # PP%: pp_goals / (gp * approx PP opps per game)
                pp_pct = pp_goals / (gp * _PP_OPPS_PER_GAME)

                return pp_pct, pp_goals_pg

            h_pp_pct, h_pp_pg = _pp_stats(home_team)
            a_pp_pct, a_pp_pg = _pp_stats(away_team)

            features["home_pp_pct"] = h_pp_pct
            features["away_pp_pct"] = a_pp_pct
            features["home_pp_goals_per_game"] = h_pp_pg
            features["away_pp_goals_per_game"] = a_pp_pg

            if not pd.isna(h_pp_pct) and not pd.isna(a_pp_pct):
                features["pp_pct_diff"] = h_pp_pct - a_pp_pct

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_gf_per_game",
            "away_gf_per_game",
            "home_pp_pct",
            "away_pp_pct",
            "home_shots_per_game",
            "away_shots_per_game",
            "home_shooting_pct",
            "away_shooting_pct",
            "home_pp_goals_per_game",
            "away_pp_goals_per_game",
            "gf_per_game_diff",
            "pp_pct_diff",
        ]

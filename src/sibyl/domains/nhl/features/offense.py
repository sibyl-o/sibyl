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

        # Season-cumulative skater_df block REMOVED (NHL campaign P2,
        # ADR-025): nhl_skater_stats has NO date column — an October training
        # game saw the team's FULL-season PP/plus-minus including future
        # games (3 of nhl_v1's top-4 importance features were this leak).
        # Honest per-game substrate does not exist yet; these features are
        # gone until a game-log ingest ships (gated iteration candidate).

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_gf_per_game",
            "away_gf_per_game",
            "home_shots_per_game",
            "away_shots_per_game",
            "home_shooting_pct",
            "away_shooting_pct",
            "gf_per_game_diff",
        ]

"""Defense feature extractor for NHL game prediction.

Computes team-level defensive statistics: goals against, shots allowed,
penalty kill percentage, and team plus/minus.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# Average opponent PP goals per game used for PK% estimation.
# League average: roughly 20% conversion on ~5 opportunities/game.
_OPP_PP_BASELINE = 0.20


class DefenseFeatureExtractor:
    """Extract defensive features for an NHL game.

    All features use season-to-date stats available *before* the game
    is played.  Goals-against and shots-allowed come from games_df;
    team plus/minus from skater_df aggregated by team.
    """

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
        skater_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract defensive features for a game.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date.
            games_df: Historical games with columns: season, game_date,
                home_team, away_team, home_score, away_score, home_shots,
                away_shots, game_state.
            skater_df: Skater stats with columns: season, team, player_id,
                plus_minus, pp_goals, games_played.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        season = game.get("season")
        game_date = game.get("game_date")

        # --- Goals against and shots allowed from games_df ---
        if games_df is not None and not games_df.empty:
            df = games_df.copy()
            if season is not None and "season" in df.columns:
                df = df[df["season"] == season]
            if game_date is not None and "game_date" in df.columns:
                df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
                # Normalize game_date directly. Previous code did
                # ``isinstance(game_date, type(df["game_date"].iloc[0]))``
                # which IndexError'd when the season filter left df empty —
                # that's *the* common case for season-start prediction
                # and for fresh-season replays, so the extractor was
                # silently failing on every prediction in those windows.
                gd = game_date if isinstance(game_date, date) else pd.Timestamp(game_date).date()
                df = df[df["game_date"] < gd]
            if "game_state" in df.columns:
                df = df[df["game_state"].str.upper().isin(["FINAL", "OFF"])]

            def _team_defense(team: str) -> tuple[float, float]:
                """Return (ga_per_game, sa_per_game) for a team."""
                home_mask = df["home_team"] == team
                away_mask = df["away_team"] == team
                h = df[home_mask]
                a = df[away_mask]
                total_games = len(h) + len(a)
                if total_games == 0:
                    return nan, nan

                # Goals against
                ga = 0.0
                if not h.empty and "away_score" in h.columns:
                    ga += float(h["away_score"].fillna(0).sum())
                if not a.empty and "home_score" in a.columns:
                    ga += float(a["home_score"].fillna(0).sum())
                ga_pg = ga / total_games

                # Shots allowed per game
                sa = 0.0
                has_shots = False
                if not h.empty and "away_shots" in h.columns:
                    sa += float(h["away_shots"].fillna(0).sum())
                    has_shots = True
                if not a.empty and "home_shots" in a.columns:
                    sa += float(a["home_shots"].fillna(0).sum())
                    has_shots = True
                sa_pg = (sa / total_games) if has_shots else nan

                return ga_pg, sa_pg

            h_ga, h_sa = _team_defense(home_team)
            a_ga, a_sa = _team_defense(away_team)

            features["home_ga_per_game"] = h_ga
            features["away_ga_per_game"] = a_ga
            features["home_sa_per_game"] = h_sa
            features["away_sa_per_game"] = a_sa

            if not pd.isna(h_ga) and not pd.isna(a_ga):
                features["ga_per_game_diff"] = a_ga - h_ga  # positive = home better
            if not pd.isna(h_sa) and not pd.isna(a_sa):
                features["sa_per_game_diff"] = a_sa - h_sa  # positive = home better

        # Season-cumulative skater_df block REMOVED (NHL campaign P2,
        # ADR-025): nhl_skater_stats has NO date column — an October training
        # game saw the team's FULL-season PP/plus-minus including future
        # games (3 of nhl_v1's top-4 importance features were this leak).
        # Honest per-game substrate does not exist yet; these features are
        # gone until a game-log ingest ships (gated iteration candidate).

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_ga_per_game",
            "away_ga_per_game",
            "home_sa_per_game",
            "away_sa_per_game",
            "ga_per_game_diff",
            "sa_per_game_diff",
        ]

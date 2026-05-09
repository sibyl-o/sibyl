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

        # --- PK% and team plus/minus from skater_df ---
        if skater_df is not None and not skater_df.empty:
            sk = skater_df.copy()
            if season is not None and "season" in sk.columns:
                sk = sk[sk["season"] == season]

            def _pk_pct(team: str) -> float | None:
                """Estimate penalty kill percentage.

                PK% = 1.0 - (opponent PP goals allowed per game / baseline).
                We approximate opponent PP goals from the GA that come on the
                PP. Since we don't have direct PK data, we use:
                PK% ~ 1.0 - (opp_pp_goals_per_game / baseline_rate).
                """
                team_sk = sk[sk["team"] == team]
                if team_sk.empty:
                    return nan
                # Opponent PP goals: look at PP goals scored *against* this team.
                # Approximate via league average minus team's relative strength.
                # Since we only have team-level pp_goals (for the team), we
                # estimate opponent pp success from games_df goals-against data.
                # For a simpler proxy, use 1.0 - (opp_pp_goals_per_game / 0.20)
                # where opp_pp_goals_per_game is estimated from the GA rate.
                has_gp = "games_played" in team_sk.columns
                gp = float(team_sk["games_played"].max()) if has_gp else nan
                if pd.isna(gp) or gp <= 0:
                    return nan

                # Use opponent PP goals: sum pp_goals from other teams' skaters
                # against this team is not directly available, so use team GA.
                # GA per game already computed above — use it as proxy for
                # opponent scoring including PP.
                key = "home_ga_per_game" if team == home_team else "away_ga_per_game"
                h_ga_val = features.get(key)
                if h_ga_val is None or pd.isna(h_ga_val):
                    return nan

                # NHL C2: Estimate PP goals against per game (~20% of all GA)
                # then compute PK% as 1 - (pp_ga / pp_opportunities)
                # League avg: ~3.0 PP opp/game, ~22% PP success = ~0.66 PP GA/game
                opp_pp_gpg = h_ga_val * 0.20
                _pp_opp_per_game = 3.0  # league average PP opportunities per game
                pk = 1.0 - (opp_pp_gpg / _pp_opp_per_game) if _pp_opp_per_game > 0 else nan
                return max(0.0, min(1.0, pk))

            def _team_plus_minus(team: str) -> float | None:
                """Sum of all skater plus/minus for the team."""
                team_sk = sk[sk["team"] == team]
                if team_sk.empty or "plus_minus" not in team_sk.columns:
                    return nan
                pm = team_sk["plus_minus"].fillna(0).sum()
                return float(pm)

            features["home_pk_pct"] = _pk_pct(home_team)
            features["away_pk_pct"] = _pk_pct(away_team)
            features["home_team_plus_minus"] = _team_plus_minus(home_team)
            features["away_team_plus_minus"] = _team_plus_minus(away_team)

        return features

    def _feature_names(self) -> list[str]:
        return [
            "home_ga_per_game",
            "away_ga_per_game",
            "home_sa_per_game",
            "away_sa_per_game",
            "home_pk_pct",
            "away_pk_pct",
            "home_team_plus_minus",
            "away_team_plus_minus",
            "ga_per_game_diff",
            "sa_per_game_diff",
        ]

"""Playoff series-state feature extractor for NHL.

Computes features that describe where a game sits within a 7-game playoff
series. These features are derived from games_df by finding prior playoff
games between the same two teams in the same season — no live API calls
required at predict time.

Features (8):
    is_playoff_game          1.0 if game_type=="P" or detected as playoff,
                             else 0.0.
    game_in_series           Game number within the series (1-7). NaN for
                             regular-season games.
    series_wins_home         Wins by home team in this series before this
                             game (0-3). NaN for regular season.
    series_wins_away         Wins by away team in this series before this
                             game (0-3). NaN for regular season.
    series_lead_home         Signed: series_wins_home - series_wins_away
                             (-3 to +3). NaN for regular season.
    home_facing_elimination  1.0 if home team has 3 series losses already
                             (i.e., trailing 0-3, 1-3, or 2-3). NaN for
                             regular season.
    away_facing_elimination  Same for away team.
    prior_game_margin_home   Signed margin of the most recent series game
                             from the home team's perspective. Positive =
                             home won by N goals, negative = home lost by
                             N. NaN for game 1 of a series or regular
                             season.

Why these features matter (under-priced by markets):
    * Series fatigue compounds non-linearly past game 4. The market prices
      "rest days" but rarely "minutes-played-cumulative-in-series".
    * Elimination games have well-documented home-ice base-rate boosts
      (~55-60% for the team avoiding elimination at home) that team-strength
      models don't capture.
    * Prior-game margin is a proxy for momentum and confidence carried into
      the next game — under-weighted by box-score-driven public consensus.
"""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

logger = logging.getLogger(__name__)

# A team needs 4 wins to clinch a best-of-7 series; trailing team is
# "facing elimination" once it has accumulated this many losses.
_ELIMINATION_LOSSES = 3

# Maximum games in a best-of-7 series.
_MAX_SERIES_GAMES = 7

# NHL playoff window: April-June. Any non-regular-season game outside
# this window is treated as not-playoff.
_PLAYOFF_MONTHS = (4, 5, 6)


class SeriesStateFeatureExtractor:
    """Compute playoff series-state features for an NHL game."""

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract series-state features.

        Args:
            game: Dict with keys: home_team, away_team, season, game_date,
                game_type (optional, "P" for playoff).
            games_df: Historical games with columns: season, game_date,
                home_team, away_team, home_score, away_score, game_type.

        Returns:
            Dict of feature_name -> float | None. Regular-season games
            return is_playoff_game=0.0 and NaN for all series-specific
            features.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}
        features["is_playoff_game"] = 0.0

        home_team = game.get("home_team", "")
        away_team = game.get("away_team", "")
        season = game.get("season")
        game_type = (game.get("game_type") or "").upper()

        game_date = _parse_game_date(game)
        if game_date is None or not home_team or not away_team:
            return features

        is_playoff = self._is_playoff(game_type, game_date, games_df, home_team, away_team, season)
        if not is_playoff:
            return features

        features["is_playoff_game"] = 1.0

        if games_df is None or games_df.empty:
            # Playoffs but no history available — assume game 1, no prior margin.
            features["game_in_series"] = 1.0
            features["series_wins_home"] = 0.0
            features["series_wins_away"] = 0.0
            features["series_lead_home"] = 0.0
            features["home_facing_elimination"] = 0.0
            features["away_facing_elimination"] = 0.0
            return features

        prior = self._prior_series_games(
            games_df,
            season=season,
            home_team=home_team,
            away_team=away_team,
            before=game_date,
        )

        n_prior = len(prior)
        features["game_in_series"] = float(min(n_prior + 1, _MAX_SERIES_GAMES))

        wins_home = 0
        wins_away = 0
        for _, row in prior.iterrows():
            row_home = str(row.get("home_team", ""))
            row_away = str(row.get("away_team", ""))
            try:
                hs = float(row.get("home_score", 0))
                as_ = float(row.get("away_score", 0))
            except (TypeError, ValueError):
                logger.debug(
                    "series_state: skipping prior row with malformed scores "
                    "(season=%s, home=%s, away=%s, game_date=%s, home_score=%r, away_score=%r)",
                    season,
                    row_home,
                    row_away,
                    row.get("game_date"),
                    row.get("home_score"),
                    row.get("away_score"),
                )
                continue
            if hs == as_:
                # Ties don't happen in NHL playoffs; defensive skip.
                continue
            row_winner = row_home if hs > as_ else row_away
            if row_winner == home_team:
                wins_home += 1
            elif row_winner == away_team:
                wins_away += 1

        features["series_wins_home"] = float(wins_home)
        features["series_wins_away"] = float(wins_away)
        features["series_lead_home"] = float(wins_home - wins_away)
        features["home_facing_elimination"] = 1.0 if wins_away >= _ELIMINATION_LOSSES else 0.0
        features["away_facing_elimination"] = 1.0 if wins_home >= _ELIMINATION_LOSSES else 0.0

        if n_prior > 0:
            last = prior.iloc[-1]
            try:
                hs = float(last.get("home_score", 0))
                as_ = float(last.get("away_score", 0))
            except (TypeError, ValueError):
                return features
            last_home = str(last.get("home_team", ""))
            # Margin from the perspective of the *current* home team.
            if last_home == home_team:
                features["prior_game_margin_home"] = float(hs - as_)
            else:
                features["prior_game_margin_home"] = float(as_ - hs)

        return features

    @staticmethod
    def _is_playoff(
        game_type: str,
        game_date: date,
        games_df: pd.DataFrame | None,
        home_team: str,
        away_team: str,
        season: int | None,
    ) -> bool:
        """Decide whether this game is a playoff game.

        Priority:
            1. Explicit game_type=="P" wins.
            2. Else, if a prior playoff game between these two teams exists
               in games_df for this season, infer this is the next game in
               the series.
            3. Else, fall back to month heuristic (May/June are unambiguously
               playoffs; April is ambiguous and conservatively false unless
               a prior playoff game exists).
        """
        if game_type == "P":
            return True

        # If games_df has a game_type column and a prior playoff game between
        # these teams in this season, this game is part of the series.
        if (
            games_df is not None
            and not games_df.empty
            and "game_type" in games_df.columns
            and season is not None
        ):
            df = games_df
            mask = (
                (df["season"] == season)
                & (df["game_type"].astype(str).str.upper() == "P")
                & (
                    ((df["home_team"] == home_team) & (df["away_team"] == away_team))
                    | ((df["home_team"] == away_team) & (df["away_team"] == home_team))
                )
            )
            if "game_date" in df.columns:
                gd = pd.to_datetime(df["game_date"]).dt.date
                mask = mask & (gd < game_date)
            if mask.any():
                return True

        # Month heuristic: May and June are unambiguously playoffs.
        if game_date.month in (5, 6):
            return True

        return False

    @staticmethod
    def _prior_series_games(
        games_df: pd.DataFrame,
        *,
        season: int | None,
        home_team: str,
        away_team: str,
        before: date,
    ) -> pd.DataFrame:
        """Return prior playoff games in this series, sorted by date asc."""
        df = games_df
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]
        if "game_type" in df.columns:
            df = df[df["game_type"].astype(str).str.upper() == "P"]
        same_matchup = ((df["home_team"] == home_team) & (df["away_team"] == away_team)) | (
            (df["home_team"] == away_team) & (df["away_team"] == home_team)
        )
        df = df[same_matchup].copy()
        if "game_date" in df.columns:
            df["game_date"] = pd.to_datetime(df["game_date"]).dt.date
            df = df[df["game_date"] < before]
            df = df.sort_values("game_date")
        return df

    def _feature_names(self) -> list[str]:
        return [
            "is_playoff_game",
            "game_in_series",
            "series_wins_home",
            "series_wins_away",
            "series_lead_home",
            "home_facing_elimination",
            "away_facing_elimination",
            "prior_game_margin_home",
        ]


def _parse_game_date(game: dict) -> date | None:
    """Safely parse game_date from a game dict to a date object."""
    raw = game.get("game_date")
    if raw is None:
        return None
    if isinstance(raw, date):
        return raw
    try:
        result = pd.Timestamp(raw).date()
    except Exception:
        return None
    return result if isinstance(result, date) else None

"""Market feature extractor for NHL game prediction.

Extracts moneyline and over/under features from odds data. All features
return NaN when odds data is unavailable -- XGBoost handles NaN natively.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)


def _american_to_prob(odds: float) -> float | None:
    """Convert American moneyline odds to an implied probability.

    Args:
        odds: American odds value (e.g. -150 or +130).

    Returns:
        Implied probability in (0, 1) or None if odds is 0.
    """
    if odds == 0:
        return None
    if odds < 0:
        abs_odds = abs(odds)
        return abs_odds / (abs_odds + 100.0)
    return 100.0 / (odds + 100.0)


class MarketFeatureExtractor:
    """Extract moneyline and totals features for an NHL game.

    When odds_df is None or empty, all 8 features are returned as NaN.
    """

    def extract(
        self,
        game: dict,
        odds_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract market features for a game.

        Args:
            game: Dict with keys: game_id (or home_team + away_team + season).
            odds_df: Odds data with columns: game_id (optional), open_ml,
                current_ml, open_total, current_total. All columns optional --
                missing columns produce NaN for the corresponding feature.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if odds_df is None or odds_df.empty:
            return features

        # Try to locate the row for this game
        row_df = self._find_game_row(game, odds_df)
        if row_df is None or row_df.empty:
            return features

        row = row_df.iloc[0]

        def _col(name: str) -> float | None:
            val = row.get(name)
            if val is None or (isinstance(val, float) and pd.isna(val)):
                return nan
            try:
                return float(val)
            except (TypeError, ValueError):
                return nan

        open_ml = _col("open_ml")
        current_ml = _col("current_ml")
        open_total = _col("open_total")
        current_total = _col("current_total")

        features["opening_line"] = open_ml
        features["current_line"] = current_ml

        if (
            open_ml is not None
            and not pd.isna(open_ml)
            and current_ml is not None
            and not pd.isna(current_ml)
        ):
            features["line_movement"] = current_ml - open_ml
            if open_ml != 0:
                features["line_movement_pct"] = (current_ml - open_ml) / abs(open_ml)

        features["opening_total"] = open_total
        features["current_total"] = current_total

        if (
            open_total is not None
            and not pd.isna(open_total)
            and current_total is not None
            and not pd.isna(current_total)
        ):
            features["total_movement"] = current_total - open_total

        # Implied probability from current moneyline (home team perspective)
        if current_ml is not None and not pd.isna(current_ml):
            prob = _american_to_prob(current_ml)
            features["implied_home_prob"] = prob if prob is not None else nan

        return features

    def _find_game_row(
        self, game: dict, odds_df: pd.DataFrame
    ) -> pd.DataFrame | None:
        """Locate the odds row for a game.

        Tries game_id first, then falls back to home_team + away_team + season
        matching.
        """
        game_id = game.get("game_id")
        if game_id is not None and "game_id" in odds_df.columns:
            match = odds_df[odds_df["game_id"] == game_id]
            if not match.empty:
                return match

        # Fallback: match by teams + season
        home = game.get("home_team")
        away = game.get("away_team")
        season = game.get("season")

        df = odds_df.copy()
        if home and "home_team" in df.columns:
            df = df[df["home_team"] == home]
        if away and "away_team" in df.columns:
            df = df[df["away_team"] == away]
        if season is not None and "season" in df.columns:
            df = df[df["season"] == season]

        return df if not df.empty else None

    def _feature_names(self) -> list[str]:
        return [
            "opening_line",
            "current_line",
            "line_movement",
            "line_movement_pct",
            "opening_total",
            "current_total",
            "total_movement",
            "implied_home_prob",
        ]

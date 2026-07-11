"""Market feature extractor for MLB — opening lines from mlb_odds_history.

Rewritten for the ADR-025 gated candidate (the NFL #1248 lesson applied
from day one): OPENING-ONLY features. Our substrate is exactly one 10:30
UTC snapshot per game day (`mlb_odds_history`, The Odds API backfill +
daily forward capture) — 10:30 UTC is 06:30 ET, before every first pitch,
so the same-day snapshot is point-in-time-safe by construction and is the
SAME data the serve path sees (train/serve parity, no closing-line class).

Features (5, replacing the 8 never-populated legacy stubs):
- ``opening_consensus``        de-vigged consensus home win probability
- ``opening_ml_dispersion``    stddev of per-book home implied probability
- ``opening_total_consensus``  mean total (over/under) line
- ``opening_total_dispersion`` stddev of the total line
- ``opening_books_count``      bookmakers quoting the moneyline

Team identity: mlb_odds_history stores The Odds API's full team names
verbatim (lossless capture); ``mlb_games`` uses Baseball-Reference-style
abbreviations. The mapping lives HERE, at wiring time, per the capture
design. Doubleheaders: the snapshot holds one event per game — events are
ranked by commence_time and matched to the game's ``game_number`` (P0's
serve fix supplies it); an unresolvable twin bill is honest NaN.
"""

from __future__ import annotations

import logging
import math

import pandas as pd

from sibyl.domains.mlb.ingestion.odds_backfill import (
    SNAPSHOT_HOUR_UTC,
    SNAPSHOT_MINUTE_UTC,
)

logger = logging.getLogger(__name__)

#: The exact feature names this extractor emits (opening-only).
OPENING_MARKET_FEATURES = (
    "opening_consensus",
    "opening_ml_dispersion",
    "opening_total_consensus",
    "opening_total_dispersion",
    "opening_books_count",
)

# mlb_games abbreviation → The Odds API full name(s). Both "Athletics"
# labels map to OAK (the API dropped "Oakland" from 2026). Verified against
# DISTINCT values of both tables on gmk, 2026-07-12.
ABBR_TO_API_NAMES: dict[str, frozenset[str]] = {
    "ARI": frozenset({"Arizona Diamondbacks"}),
    "ATL": frozenset({"Atlanta Braves"}),
    "BAL": frozenset({"Baltimore Orioles"}),
    "BOS": frozenset({"Boston Red Sox"}),
    "CHC": frozenset({"Chicago Cubs"}),
    "CIN": frozenset({"Cincinnati Reds"}),
    "CLE": frozenset({"Cleveland Guardians"}),
    "COL": frozenset({"Colorado Rockies"}),
    "CWS": frozenset({"Chicago White Sox"}),
    "DET": frozenset({"Detroit Tigers"}),
    "HOU": frozenset({"Houston Astros"}),
    "KCR": frozenset({"Kansas City Royals"}),
    "LAA": frozenset({"Los Angeles Angels"}),
    "LAD": frozenset({"Los Angeles Dodgers"}),
    "MIA": frozenset({"Miami Marlins"}),
    "MIL": frozenset({"Milwaukee Brewers"}),
    "MIN": frozenset({"Minnesota Twins"}),
    "NYM": frozenset({"New York Mets"}),
    "NYY": frozenset({"New York Yankees"}),
    "OAK": frozenset({"Athletics", "Oakland Athletics"}),
    "PHI": frozenset({"Philadelphia Phillies"}),
    "PIT": frozenset({"Pittsburgh Pirates"}),
    "SDP": frozenset({"San Diego Padres"}),
    "SEA": frozenset({"Seattle Mariners"}),
    "SFG": frozenset({"San Francisco Giants"}),
    "STL": frozenset({"St. Louis Cardinals"}),
    "TBR": frozenset({"Tampa Bay Rays"}),
    "TEX": frozenset({"Texas Rangers"}),
    "TOR": frozenset({"Toronto Blue Jays"}),
    "WSN": frozenset({"Washington Nationals"}),
}


def _american_to_prob(odds: float | None) -> float | None:
    """American moneyline → implied probability (vig included)."""
    if odds is None or odds == 0 or (isinstance(odds, float) and math.isnan(odds)):
        return None
    if odds < 0:
        return abs(odds) / (abs(odds) + 100.0)
    return 100.0 / (odds + 100.0)


def _devig_home_prob(home_ml: float | None, away_ml: float | None) -> float | None:
    """Pairwise de-vig: home share of the two-way implied book."""
    ph, pa = _american_to_prob(home_ml), _american_to_prob(away_ml)
    if ph is None or pa is None or ph + pa <= 0:
        return None
    return ph / (ph + pa)


class MarketFeatureExtractor:
    """Opening-line features from the daily 10:30Z odds snapshot."""

    def extract(
        self,
        game: dict,
        odds_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract the 5 opening features; NaN whenever data is absent.

        Args:
            game: Dict with home_team/away_team (mlb_games abbreviations),
                game_date, and game_number (doubleheader disambiguation).
            odds_df: Rows from mlb_odds_history with columns captured_date,
                event_id, commence_time, home_team, away_team, market_type,
                home_ml, away_ml, over_under (API team names verbatim).
        """
        nan = float("nan")
        features: dict[str, float | None] = dict.fromkeys(OPENING_MARKET_FEATURES, nan)

        if odds_df is None or len(odds_df) == 0:
            return features
        home_names = ABBR_TO_API_NAMES.get(str(game.get("home_team", "")))
        away_names = ABBR_TO_API_NAMES.get(str(game.get("away_team", "")))
        game_date = game.get("game_date")
        if not home_names or not away_names or game_date is None:
            return features

        try:
            target_date = pd.to_datetime(game_date).date()
            rows = odds_df[
                (pd.to_datetime(odds_df["captured_date"]).dt.date == target_date)
                & (odds_df["home_team"].isin(home_names))
                & (odds_df["away_team"].isin(away_names))
            ]
            if rows.empty:
                return features

            # PIT guard (panel round): the 10:30Z premise fails for
            # international openers (Tokyo/Seoul first pitch ~09:00-10:00Z)
            # — a snapshot at/after first pitch is closing/live data, not an
            # opening line. Drop any event already underway at the snapshot
            # instant; honest NaN beats leaked marquee games.
            snapshot_instant = pd.Timestamp(target_date, tz="UTC") + pd.Timedelta(
                hours=SNAPSHOT_HOUR_UTC, minutes=SNAPSHOT_MINUTE_UTC
            )
            commence = pd.to_datetime(rows["commence_time"], utc=True)
            rows = rows[commence > snapshot_instant]
            if rows.empty:
                return features

            event_ids = list(rows["event_id"].unique())
            if len(event_ids) > 1:
                # Doubleheader: rank the snapshot's events by commence_time
                # and match the game_number the P0 serve fix supplies.
                starts = rows.groupby("event_id")["commence_time"].min().sort_values()
                if starts.duplicated().any():
                    # Twin bill with identical scheduled starts — commence-
                    # time rank cannot honestly disambiguate. NaN.
                    return features
                order = starts.index.tolist()
                try:
                    idx = int(game.get("game_number") or 1) - 1
                    if idx < 0:
                        raise IndexError(idx)
                    event_ids = [order[idx]]
                except (IndexError, TypeError, ValueError):
                    logger.debug(
                        "market: unresolvable doubleheader %s@%s %s — NaN",
                        game.get("away_team"),
                        game.get("home_team"),
                        target_date,
                    )
                    return features
            event_rows = rows[rows["event_id"] == event_ids[0]]

            h2h = event_rows[event_rows["market_type"] == "h2h"]
            probs = [
                p
                for p in (_devig_home_prob(r["home_ml"], r["away_ml"]) for _, r in h2h.iterrows())
                if p is not None
            ]
            if probs:
                s = pd.Series(probs, dtype=float)
                features["opening_consensus"] = float(s.mean())
                features["opening_ml_dispersion"] = float(s.std()) if len(s) > 1 else nan
                features["opening_books_count"] = float(len(s))

            totals = event_rows[event_rows["market_type"] == "totals"]["over_under"].dropna()
            if len(totals) > 0:
                features["opening_total_consensus"] = float(totals.mean())
                features["opening_total_dispersion"] = (
                    float(totals.std()) if len(totals) > 1 else nan
                )
        except Exception:
            logger.warning("market feature extraction failed", exc_info=True)

        return features

    def _feature_names(self) -> list[str]:
        return list(OPENING_MARKET_FEATURES)

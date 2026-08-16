"""Glicko-2 rating feature extractor for MLB game prediction.

Computes team strength ratings using the Glicko-2 system (Glickman 2013),
which extends Elo with rating deviation (uncertainty) and volatility
(consistency).  Provides 7 features: raw ratings, rating diff, rating
deviations, win probability, and RD diff.

Uses the shared ``Glicko2System`` from ``sibyl.domains.shared.glicko2``
with MLB-appropriate parameters (tau=0.5, home_advantage=24).
"""

from __future__ import annotations

import copy
import logging
from datetime import date

import pandas as pd

from sibyl.domains.shared.glicko2 import Glicko2System

logger = logging.getLogger(__name__)

# MLB home-field advantage is ~54% win rate, which translates to roughly
# 24 Elo points (much less than NFL's ~48).
_MLB_HOME_ADVANTAGE = 24


class Glicko2FeatureExtractor:
    """Extract Glicko-2 rating features for an MLB game.

    Maintains an internal ``Glicko2System`` that is incrementally updated
    as games are processed.  A set of already-processed game IDs avoids
    replaying results, and a snapshot cache keyed on the max prior game
    date allows efficient extraction during training batches where many
    games share overlapping histories.
    """

    def __init__(self) -> None:
        import threading

        self._system = Glicko2System(
            tau=0.5,
            default_rating=1500.0,
            home_advantage=_MLB_HOME_ADVANTAGE,
        )
        self._games_processed: set[int] = set()
        # Snapshot cache: max_game_date -> (Glicko2System copy, processed set copy).
        # The key is date-only (not season): Glicko-2 accumulates across seasons so
        # the system state at a given date is the same regardless of which game's
        # season we're currently extracting for.  Dropping season from the key is
        # correctness hygiene, not a perf rescue — MLB seasons don't overlap in
        # date, so the old (season, date) key almost never produced an extra miss
        # (only cross-season boundary cases, e.g. a new-season game whose history
        # still ends on the previous season's final date).  It was NOT the cause
        # of the 2026-08-16 retrain timeout (OPS #2845), which was transient host
        # contention; see deploy/systemd/sibyl-retrain-mlb.service.
        self._cache: dict[date, tuple[Glicko2System, set[int]]] = {}
        self._cache_lock = threading.Lock()

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None,
    ) -> dict[str, float | None]:
        """Extract Glicko-2 rating features for a game.

        Args:
            game: Dict with keys: home_team, away_team, game_date, season.
            games_df: Historical MLB games with columns: game_id, season,
                game_date, home_team, away_team, home_score, away_score,
                status.

        Returns:
            Dict of feature_name -> float | None.  Returns NaN for all
            features when input data is missing.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        if games_df is None or games_df.empty:
            return features

        home_team = game.get("home_team")
        away_team = game.get("away_team")
        game_date = game.get("game_date")

        if not home_team or not away_team or game_date is None:
            return features

        # Normalize game_date to a date object
        if not isinstance(game_date, date):
            try:
                game_date = pd.Timestamp(game_date).date()
            except Exception:
                return features

        # --- Filter to completed games before this game's date ---
        df = games_df.copy()
        if "game_date" in df.columns:
            df["game_date"] = pd.to_datetime(df["game_date"]).dt.date

        # Do NOT filter by season — Glicko-2 ratings are designed to accumulate
        # across seasons, carrying reputation forward. Filtering to a single season
        # would lose all cross-season reputation carryover.

        if "status" in df.columns:
            df = df[df["status"].str.upper() == "FINAL"]

        df = df[df["game_date"] < game_date]
        df = df.sort_values("game_date")

        if df.empty:
            # No prior games — return default ratings
            return self._default_features(home_team, away_team)

        # --- Determine cache key ---
        max_prior_date = df["game_date"].iloc[-1]
        cache_key = max_prior_date

        # --- Restore from cache or build fresh ---
        with self._cache_lock:
            cached = self._cache.get(cache_key)
        if cached is not None:
            self._system, self._games_processed = (
                copy.deepcopy(cached[0]),
                set(cached[1]),
            )
        else:
            # Reset system for a fresh build
            self._system = Glicko2System(
                tau=0.5,
                default_rating=1500.0,
                home_advantage=_MLB_HOME_ADVANTAGE,
            )
            self._games_processed = set()

        # --- Process unprocessed games ---
        for _, row in df.iterrows():
            gid = row.get("game_id")
            if gid is not None and gid in self._games_processed:
                continue

            h_team = row.get("home_team")
            a_team = row.get("away_team")
            h_score = row.get("home_score")
            a_score = row.get("away_score")

            if h_team is None or a_team is None:
                continue
            if h_score is None or a_score is None:
                continue
            if pd.isna(h_score) or pd.isna(a_score):
                continue

            h_score_f = float(h_score)
            a_score_f = float(a_score)

            # Convert to Glicko-2 outcomes (1.0=win, 0.0=loss)
            if h_score_f > a_score_f:
                outcome_h, outcome_a = 1.0, 0.0
            elif a_score_f > h_score_f:
                outcome_h, outcome_a = 0.0, 1.0
            else:
                outcome_h, outcome_a = 0.5, 0.5

            self._system.update(
                str(h_team),
                str(a_team),
                outcome_h,
                outcome_a,
                home=str(h_team),
            )

            if gid is not None:
                self._games_processed.add(gid)

        # --- Cache the current state ---
        with self._cache_lock:
            self._cache[cache_key] = (
                copy.deepcopy(self._system),
                set(self._games_processed),
            )

        # --- Extract features ---
        home_rating = self._system.get_rating(str(home_team))
        away_rating = self._system.get_rating(str(away_team))

        features["home_glicko_rating"] = home_rating.elo
        features["away_glicko_rating"] = away_rating.elo
        features["glicko_rating_diff"] = home_rating.elo - away_rating.elo
        features["home_glicko_rd"] = home_rating.rd
        features["away_glicko_rd"] = away_rating.rd
        features["glicko_win_prob"] = self._system.win_probability(
            str(home_team),
            str(away_team),
            home=True,
        )
        features["glicko_rd_diff"] = away_rating.rd - home_rating.rd

        return features

    def _default_features(
        self,
        home_team: str,
        away_team: str,
    ) -> dict[str, float | None]:
        """Return features using default (unplayed) ratings."""
        system = Glicko2System(
            tau=0.5,
            default_rating=1500.0,
            home_advantage=_MLB_HOME_ADVANTAGE,
        )
        home_r = system.get_rating(home_team)
        away_r = system.get_rating(away_team)

        return {
            "home_glicko_rating": home_r.elo,
            "away_glicko_rating": away_r.elo,
            "glicko_rating_diff": home_r.elo - away_r.elo,
            "home_glicko_rd": home_r.rd,
            "away_glicko_rd": away_r.rd,
            "glicko_win_prob": system.win_probability(
                home_team,
                away_team,
                home=True,
            ),
            "glicko_rd_diff": away_r.rd - home_r.rd,
        }

    def _feature_names(self) -> list[str]:
        return [
            "home_glicko_rating",
            "away_glicko_rating",
            "glicko_rating_diff",
            "home_glicko_rd",
            "away_glicko_rd",
            "glicko_win_prob",
            "glicko_rd_diff",
        ]

"""NHL feature extractor orchestrator.

Calls all 8 sub-extractors and merges results into a single feature dict.
Exceptions in individual sub-extractors are caught and logged so a failure
in one group never prevents the remaining groups from running.

Feature groups (~89 features):
    - Goaltending (21): starter SV%/GAA/GSAA/SO/GS, backup GAA, diffs, 6g rolling
    - Offense (12):     GF/game, PP%, shots, shooting%, PP goals/game, diffs
    - Defense (10):     GA/game, SA/game, PK%, team +/-, diffs
    - Situational (12): home ice, rest, B2B, win%, schedule, playoff hunt
    - Fatigue (8):      games last 7d/14d, fatigue score, advantage, flag
    - Momentum (10):    win streaks, goal diffs, Pythagorean win%, scoring trend
    - Matchup (8):      H2H record, division/conference flags, div/conf win%
    - Market (8):       opening/current line, line movement, totals, implied prob

Usage:
    extractor = NHLFeatureExtractor()
    features = extractor.extract(
        game, games_df=games_df, goalie_df=goalie_df, ...
    )
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any

import pandas as pd

from sibyl.domains.nhl.features.defense import DefenseFeatureExtractor
from sibyl.domains.nhl.features.edge_features import EdgeFeatureExtractor
from sibyl.domains.nhl.features.fatigue import FatigueFeatureExtractor
from sibyl.domains.nhl.features.goaltending import GoaltendingFeatureExtractor
from sibyl.domains.nhl.features.market import MarketFeatureExtractor
from sibyl.domains.nhl.features.matchup import MatchupFeatureExtractor
from sibyl.domains.nhl.features.momentum import MomentumFeatureExtractor
from sibyl.domains.nhl.features.offense import OffenseFeatureExtractor
from sibyl.domains.nhl.features.series_state import SeriesStateFeatureExtractor
from sibyl.domains.nhl.features.situational import SituationalFeatureExtractor
from sibyl.domains.nhl.features.xgoals import XGoalsCalculator

logger = logging.getLogger(__name__)


def _coerce_date(value: Any) -> date | None:
    """Coerce a game-date value (date / datetime / Timestamp / ISO string) to a
    ``date``, or ``None`` if absent or unparseable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        ts = pd.to_datetime(value)
    except (ValueError, TypeError):
        return None
    # Build a plain date explicitly so the return type is date, not pandas' Any.
    return date(ts.year, ts.month, ts.day)


class NHLFeatureExtractor:
    """Orchestrates all 8 NHL sub-extractors.

    Sub-extractor failures are caught and logged -- the remaining groups
    still run and their features are included.  XGBoost handles NaN
    natively so a failed group results in NaN features rather than
    a hard crash.

    Args:
        db: Optional NHLDatabase instance. Reserved for future use when
            sub-extractors may need to query the DB directly.
    """

    def __init__(self, db: Any = None) -> None:
        self._db = db
        self._goaltending = GoaltendingFeatureExtractor()
        self._offense = OffenseFeatureExtractor()
        self._defense = DefenseFeatureExtractor()
        self._situational = SituationalFeatureExtractor()
        self._fatigue = FatigueFeatureExtractor()
        self._momentum = MomentumFeatureExtractor()
        self._matchup = MatchupFeatureExtractor()
        self._market = MarketFeatureExtractor()
        self._edge = EdgeFeatureExtractor()
        self._series_state = SeriesStateFeatureExtractor()
        # Shot-quality / expected-goals proxy. Was implemented + tested but never
        # wired into the orchestrator (orphaned); consumes the game-level games_df
        # (home/away shots already present) per team, PIT-filtered to the game date.
        self._xgoals = XGoalsCalculator()

    def extract(
        self,
        game: dict,
        *,
        games_df: pd.DataFrame | None = None,
        goalie_df: pd.DataFrame | None = None,
        skater_df: pd.DataFrame | None = None,
        rosters_df: pd.DataFrame | None = None,
        standings_df: pd.DataFrame | None = None,
        odds_df: pd.DataFrame | None = None,
        edge_puck_df: pd.DataFrame | None = None,
        edge_skater_season_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract all features for a single game.

        Args:
            game: Dict with game metadata (home_team, away_team, season,
                game_date, home_starter_id, away_starter_id, etc.).
            games_df: Historical game results for win% and momentum.
            goalie_df: Season goalie statistics.
            skater_df: Season skater statistics.
            rosters_df: Roster data (reserved for future injury features).
            standings_df: Optional standings for playoff hunt features.
            odds_df: Optional betting odds for market features.

        Returns:
            Dict mapping feature_name -> float | None. Missing features
            (due to extractor failure or absent data) are NaN.
        """
        features: dict[str, float | None] = {}

        features.update(
            self._safe_merge(
                "goaltending",
                self._goaltending.extract,
                game,
                goalie_df,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "offense",
                self._offense.extract,
                game,
                games_df,
                skater_df,
            )
        )
        features.update(
            self._safe_merge(
                "defense",
                self._defense.extract,
                game,
                games_df,
                skater_df,
            )
        )
        features.update(
            self._safe_merge(
                "situational",
                self._situational.extract,
                game,
                games_df,
                standings_df,
            )
        )
        features.update(
            self._safe_merge(
                "fatigue",
                self._fatigue.extract,
                game,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "momentum",
                self._momentum.extract,
                game,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "matchup",
                self._matchup.extract,
                game,
                games_df,
            )
        )
        features.update(
            self._safe_merge(
                "market",
                self._market.extract,
                game,
                odds_df,
            )
        )
        features.update(
            self._safe_merge(
                "edge",
                self._edge.extract,
                game,
                edge_puck_df=edge_puck_df,
                edge_skater_season_df=edge_skater_season_df,
            )
        )
        features.update(
            self._safe_merge(
                "series_state",
                self._series_state.extract,
                game,
                games_df,
            )
        )
        features.update(self._safe_merge("xgoals", self._xgoals_merge, game, games_df))

        return features

    def _xgoals_merge(self, game: dict, games_df: pd.DataFrame | None) -> dict[str, float | None]:
        """xG / shot-quality features for the home and away teams, prefixed.

        XGoalsCalculator is per-team and PIT-filters on a strict
        ``game_date < target_date``, so a missing/unparseable game date yields
        NO xG features (rather than leaking the current game's result).
        """
        out: dict[str, float | None] = {}
        if games_df is None or games_df.empty:
            return out
        target_date = _coerce_date(game.get("game_date"))
        if target_date is None:
            return out  # no PIT anchor → emit nothing rather than risk leakage
        for side in ("home", "away"):
            team = game.get(f"{side}_team")
            if not team:
                continue
            feats = self._xgoals.extract_features(games_df, team, target_date=target_date)
            for name, value in feats.items():
                out[f"{side}_{name}"] = value
        return out

    def feature_names(self) -> list[str]:
        """Return sorted canonical list of all feature names."""
        return sorted(self._empty_features().keys())

    def core_feature_names(self) -> list[str]:
        """Return feature names that should be non-NaN for a complete game row.

        Supplementary features (market, standings-based playoff hunt)
        require external data sources that may be unavailable. Core features
        are derived from the game record + standard season stats.
        """
        supplementary = {
            # Market features (require odds API)
            "opening_line",
            "current_line",
            "line_movement",
            "line_movement_pct",
            "opening_total",
            "current_total",
            "total_movement",
            "implied_home_prob",
            # Standings-based (optional)
            "is_playoff_hunt",
        }
        # EDGE features (require migration 012 + EDGE ingest timer running);
        # backfills lag the schedule, so they're treated as supplementary
        # rather than core. Trainers can opt in to require them.
        supplementary.update(self._edge.feature_names())
        # Series-state features are NaN for regular-season games by design,
        # so they're supplementary. is_playoff_game itself is always defined
        # (0.0 outside playoffs) and stays in core.
        supplementary.update(
            {
                "game_in_series",
                "series_wins_home",
                "series_wins_away",
                "series_lead_home",
                "home_facing_elimination",
                "away_facing_elimination",
                "prior_game_margin_home",
            }
        )
        # xG features depend on shot columns that may be absent for older games
        # and are NaN until a model is retrained to include them — supplementary.
        for side in ("home", "away"):
            supplementary.update(f"{side}_{n}" for n in self._xgoals._feature_names())
        return [n for n in self.feature_names() if n not in supplementary]

    def _safe_merge(
        self,
        name: str,
        fn: Any,
        *args: Any,
        **kwargs: Any,
    ) -> dict[str, float | None]:
        """Call fn(*args, **kwargs) and return the result dict.

        On any exception, logs a warning and returns an empty dict so the
        remaining extractors still run.
        """
        try:
            return fn(*args, **kwargs)  # type: ignore[no-any-return]
        except Exception as exc:
            logger.warning("NHL %s extractor failed: %s", name, exc)
            return {}

    def _empty_features(self) -> dict[str, None]:
        """Return all feature names mapped to None (canonical name source)."""
        all_names: list[str] = []
        all_names.extend(self._goaltending._feature_names())
        all_names.extend(self._offense._feature_names())
        all_names.extend(self._defense._feature_names())
        all_names.extend(self._situational._feature_names())
        all_names.extend(self._fatigue._feature_names())
        all_names.extend(self._momentum._feature_names())
        all_names.extend(self._matchup._feature_names())
        all_names.extend(self._market._feature_names())
        all_names.extend(self._edge.feature_names())
        all_names.extend(self._series_state._feature_names())
        for side in ("home", "away"):
            all_names.extend(f"{side}_{n}" for n in self._xgoals._feature_names())
        return {n: None for n in all_names}

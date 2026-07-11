"""NFL feature orchestrator.

Ties all 8 feature sub-extractors into a single extract() call that produces
the full feature vector for an NFL game. Handles caching, graceful degradation,
and home/away prefixing for team-level extractors.

Feature modules and their interfaces:
- PlayFeatureExtractor: extract_offensive/defensive/possession/playcalling(team, season, week)
                        extract_turnover_luck(home, away, season, week) → matchup-level
- TrackingFeatureExtractor: extract(team, season, week) → team-level
- QBRFeatureExtractor: extract(team, season, week) → team-level
- OpponentFeatureExtractor: extract(home, away, season, week) → matchup-level
- SituationalFeatureExtractor: extract(home, away, season, week) → matchup-level
- MarketFeatureExtractor: extract(home, away, season, week) → matchup-level
- SyntheticFeatureExtractor: extract(base_features) → derived (no DB)
- SemanticFeatureExtractor: extract(home, away, season, week) → matchup-level
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sibyl.domains.nfl.features.elo_features import EloFeatureExtractor
from sibyl.domains.nfl.features.market_features import MarketFeatureExtractor
from sibyl.domains.nfl.features.opponent_features import OpponentFeatureExtractor
from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor
from sibyl.domains.nfl.features.qbr_features import QBRFeatureExtractor
from sibyl.domains.nfl.features.semantic_features import SemanticFeatureExtractor
from sibyl.domains.nfl.features.situational_features import SituationalFeatureExtractor
from sibyl.domains.nfl.features.situational_v5 import SituationalV5FeatureExtractor
from sibyl.domains.nfl.features.snap_continuity import SnapContinuityFeatureExtractor
from sibyl.domains.nfl.features.synthetic_features import SyntheticFeatureExtractor
from sibyl.domains.nfl.features.tracking_features import TrackingFeatureExtractor

logger = logging.getLogger(__name__)


class NFLFeatureExtractor:
    """Orchestrates all NFL feature extraction into a single feature vector.

    Manages 8 sub-extractors, applies home/away prefixes for team-level
    features, and provides caching + graceful degradation.
    """

    CACHE_TTL = 300  # 5 minutes

    def __init__(self, db: Any) -> None:
        self.db = db
        self._play = PlayFeatureExtractor(db)
        self._tracking = TrackingFeatureExtractor(db)
        self._qbr = QBRFeatureExtractor(db)
        self._opponent = OpponentFeatureExtractor(db)
        self._situational = SituationalFeatureExtractor(db)
        self._situational_v5 = SituationalV5FeatureExtractor(db)
        self._elo = EloFeatureExtractor(db)
        self._snap = SnapContinuityFeatureExtractor(db)
        self._market = MarketFeatureExtractor(db)
        self._synthetic = SyntheticFeatureExtractor()
        self._semantic = SemanticFeatureExtractor(db)
        self._cache: dict[tuple, tuple[dict[str, float], float]] = {}

    def extract(self, home_team: str, away_team: str, season: int, week: int) -> dict[str, float]:
        """Extract full feature vector for an NFL game.

        Args:
            home_team: Home team abbreviation (e.g., "KC")
            away_team: Away team abbreviation (e.g., "BAL")
            season: Season year
            week: Week number (1-22)

        Returns:
            Dictionary of all features (386 expected).
        """
        cache_key = (home_team, away_team, season, week)
        now = time.time()

        if cache_key in self._cache:
            features, ts = self._cache[cache_key]
            if now - ts < self.CACHE_TTL:
                return features

        try:
            features = self._extract_all(home_team, away_team, season, week)
        except Exception:
            logger.exception(
                "Feature extraction failed for %s vs %s (s%d w%d), returning defaults",
                home_team,
                away_team,
                season,
                week,
            )
            features = self._default_features()

        self._cache[cache_key] = (features, now)
        return features

    def clear_cache(self) -> None:
        """Clear the feature cache."""
        self._cache.clear()

    def _extract_all(
        self, home_team: str, away_team: str, season: int, week: int
    ) -> dict[str, float]:
        """Run all sub-extractors and merge results."""
        features: dict[str, float] = {}

        # --- Team-level extractors (called per team, prefixed home_/away_) ---
        for prefix, team in [("home", home_team), ("away", away_team)]:
            # Play features (4 team-level methods)
            for method_name in [
                "extract_offensive",
                "extract_defensive",
                "extract_possession_value",
                "extract_playcalling",
            ]:
                self._safe_merge(
                    features,
                    prefix,
                    lambda m=method_name, t=team: getattr(self._play, m)(t, season, week),
                    method_name,
                )

            # Tracking features
            self._safe_merge(
                features,
                prefix,
                lambda t=team: self._tracking.extract(t, season, week),
                "tracking",
            )

            # QBR features
            self._safe_merge(
                features,
                prefix,
                lambda t=team: self._qbr.extract(t, season, week),
                "qbr",
            )

        # --- Matchup-level extractors (called once, no prefix) ---

        # Turnover luck (matchup-level method on PlayFeatureExtractor)
        self._safe_merge(
            features,
            None,
            lambda: self._play.extract_turnover_luck(home_team, away_team, season, week),
            "turnover_luck",
        )

        # Opponent-adjusted features
        self._safe_merge(
            features,
            None,
            lambda: self._opponent.extract(home_team, away_team, season, week),
            "opponent",
        )

        # Situational features
        self._safe_merge(
            features,
            None,
            lambda: self._situational.extract(home_team, away_team, season, week),
            "situational",
        )

        # Situational v5 features (structural: week/divisional/venue/playoff proxy)
        self._safe_merge(
            features,
            None,
            lambda: self._situational_v5.extract(home_team, away_team, season, week),
            "situational_v5",
        )

        # Elo rating features (PIT walk-forward from the futures Elo)
        self._safe_merge(
            features,
            None,
            lambda: self._elo.extract(home_team, away_team, season, week),
            "elo",
        )

        # Snap-count continuity features (roster/usage stability + QB streak)
        self._safe_merge(
            features,
            None,
            lambda: self._snap.extract(home_team, away_team, season, week),
            "snap_continuity",
        )

        # Market features
        self._safe_merge(
            features,
            None,
            lambda: self._market.extract(home_team, away_team, season, week),
            "market",
        )

        # Semantic features
        self._safe_merge(
            features,
            None,
            lambda: self._semantic.extract(home_team, away_team, season, week),
            "semantic",
        )

        # --- Derived features (synthetic, computed from base features) ---
        self._safe_merge(
            features,
            None,
            lambda: self._synthetic.extract(features),
            "synthetic",
        )

        return features

    def _safe_merge(
        self,
        target: dict[str, float],
        prefix: str | None,
        extractor_fn: Any,
        label: str,
    ) -> None:
        """Call an extractor and merge results, logging on failure."""
        try:
            result = extractor_fn()
            if prefix:
                for k, v in result.items():
                    target[f"{prefix}_{k}"] = v
            else:
                target.update(result)
        except Exception:
            logger.warning("Sub-extractor '%s' failed, skipping", label, exc_info=True)

    def _default_features(self) -> dict[str, float]:
        """Return a minimal set of safe default features."""
        defaults: dict[str, float] = {}
        for prefix in ("home", "away"):
            defaults[f"{prefix}_off_epa_per_play"] = 0.0
            defaults[f"{prefix}_off_success_rate"] = 0.45
            defaults[f"{prefix}_off_points_per_game"] = 22.0
            defaults[f"{prefix}_def_epa_allowed_per_play"] = 0.0
            defaults[f"{prefix}_def_points_allowed_per_game"] = 22.0

        # Opponent-adjusted split defaults (38 features)
        defaults.update(OpponentFeatureExtractor._default_split_features())

        return defaults

"""Situational-v5 features for NFL — STUB for August 2026 retrain.

This module is a planned-but-not-implemented placeholder. See
``docs/plans/2026-05-02-nfl-v5-retrain.md`` for the full design.

The intent is to mirror the NHL series-state extractor pattern:
small, structurally-informative features the public knows but that
markets systematically under-weight at the margins.

Planned features (7):
    week_in_season          1-18 regular + 19-22 playoffs
    is_divisional           Same-division opponent flag
    is_primetime            SNF/MNF/TNF flag
    home_bye_last_week      Off-bye flag (home)
    away_bye_last_week      Off-bye flag (away)
    playoff_implication_score   Continuous: shift in playoff prob
    weather_extreme         Outdoor + (cold or windy) flag

Until the August retrain, this extractor returns empty/NaN features
so it's safe to wire into the orchestrator without breaking v4.

This is intentionally a thin stub. It exists so that:

  1. The August retrain has a known import path to fill in.
  2. Tests can be authored now against the contract (8 feature names).
  3. CLAUDE.md / KEY_CLASSES.md can list the planned addition without
     it being vaporware.
"""

from __future__ import annotations

import logging

import pandas as pd

logger = logging.getLogger(__name__)


_PLANNED_FEATURE_NAMES = (
    "week_in_season",
    "is_divisional",
    "is_primetime",
    "home_bye_last_week",
    "away_bye_last_week",
    "playoff_implication_score",
    "weather_extreme",
)


class SituationalV5FeatureExtractor:
    """STUB — planned for v5. Returns NaN for all planned features.

    The ``extract`` signature is finalized so the August retrain only
    needs to implement the bodies. Adding this extractor to the
    orchestrator BEFORE implementation is a no-op; XGBoost handles
    NaN columns natively, and v4 was trained without these columns
    so they aren't in v4's feature_names schema either.

    To make these features ACTIVE during retrain:
      1. Replace the NaN body with real computations.
      2. Wire into ``NFLFeatureExtractor`` orchestrator.
      3. Retrain XGBoost so feature_names.json contains the new names.
      4. Validate via ``scripts/refit_beta_cal.py --domain nfl`` before
         shipping the artifact.
    """

    def extract(
        self,
        game: dict,
        games_df: pd.DataFrame | None = None,
        injury_df: pd.DataFrame | None = None,
        weather: dict | None = None,
    ) -> dict[str, float | None]:
        """Return all planned features as NaN (stub behaviour).

        Real implementations will fill these in — see
        ``docs/plans/2026-05-02-nfl-v5-retrain.md`` for the per-feature spec.

        Args:
            game: Game dict — home_team, away_team, season, game_date,
                week, kickoff_time (for primetime).
            games_df: Historical games (used for byes by checking each
                team's prior-week presence).
            injury_df: Injury report (unused in stub; planned for
                playoff_implication_score's QB continuity component).
            weather: Optional dict with temp_f, wind_mph, precip
                (used by weather_extreme).
        """
        nan = float("nan")
        return {name: nan for name in _PLANNED_FEATURE_NAMES}

    def feature_names(self) -> list[str]:
        return list(_PLANNED_FEATURE_NAMES)

"""
MLB domain plugin for Sibyl.

Bundles the MLB contract parser and prediction model, following the
reference NFL plugin pattern. MLB contracts are identified by the
KXMLB prefix on Kalshi.

Usage:
    from sibyl.domains.mlb.plugin import MLBDomainPlugin
    from sibyl.domains.registry import DomainRegistry

    registry = DomainRegistry()
    registry.register(MLBDomainPlugin())
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser

logger = logging.getLogger(__name__)

_CONTEXT_TTL = 300  # 5-minute cache for supporting DataFrames
_ET = ZoneInfo("America/New_York")


def _current_mlb_season() -> int:
    """Current MLB season label = calendar year (an MLB season runs Mar–Oct of
    one year). Used to default the prediction-context season when the config
    doesn't pin one — without it get_prediction_context returns no DataFrames
    and the model silently scores every contract at 0.5/confidence-0."""
    return datetime.now(_ET).year


class MLBDomainPlugin(DomainPlugin):
    """MLB domain plugin.

    Provides MLB-specific contract parsing (KXMLB-* IDs) and an
    XGBoost prediction model skeleton. The model is lazy-loaded on
    first call to get_model().
    """

    def __init__(self, model_dir: str = "", config: dict[str, Any] | None = None) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = MLBContractParser()
        self._model: MLBPredictionModel | None = None
        self._db: Any = None
        self._cached_context: dict[str, Any] = {}
        self._cache_time: float = 0.0
        self._routing_health_cache: tuple[bool, str | None] = (False, "mlb_db_uninitialized")
        self._routing_health_at: float = 0.0
        # Auto-initialize DB from environment if psycopg2 is available
        try:
            from sibyl.domains.mlb.db import MLBDatabase

            self._db = MLBDatabase()
        except Exception:
            pass

    @property
    def name(self) -> str:
        return "mlb"

    def get_model(self) -> PredictionModel:
        """Create or return the cached MLB prediction model."""
        if self._model is None:
            self._model = MLBPredictionModel(
                model_dir=self._model_dir,
                db=self._db,
                bayesian_blend=self._config.get("bayesian_blend", 0.0),
            )
        return self._model

    def get_parser(self) -> ContractParser:
        """Return the MLB contract parser."""
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return MLB prediction context including supporting DataFrames.

        Queries the DB for all supporting DataFrames needed by the feature
        extractor (games, pitching, batting, statcast, rosters, standings,
        game-level boxscores).  Results are cached with a 5-minute TTL.

        Args:
            metadata: Parsed contract metadata (unused currently — season
                is read from stored config rather than the contract ID to
                allow override for historical backtesting).

        Returns:
            dict with "season" and DataFrame keys for feature extraction.
        """
        ctx: dict[str, Any] = {}
        # Default to the current MLB season when the config doesn't pin one
        # (paper configs never do). Previously an absent season left ctx empty
        # → zero feature DataFrames → the model scored every contract at
        # 0.5/confidence-0 silently. An explicit config season still wins
        # (e.g. historical backtests). Off-season the query returns an empty
        # frame, so the model falls back to its no-edge stub — no garbage trade.
        season = self._config.get("season")
        if season is None:
            season = _current_mlb_season()
        ctx["season"] = season

        if self._db is not None:
            ctx.update(self._get_cached_context(season))

        return ctx

    def _get_cached_context(self, season: int) -> dict[str, Any]:
        """Query supporting DataFrames from DB, cached with TTL.

        Reuses the same SQL patterns as trainer._query_supporting_data()
        and trainer._query_game_level_data().  On any query failure,
        returns an empty DataFrame for that key (graceful degradation).
        """
        now = time.monotonic()
        if (
            self._cached_context
            and self._cached_context.get("_season") == season
            and (now - self._cache_time) < _CONTEXT_TTL
        ):
            return self._cached_context

        # ADR-025: the season-cumulative frames (pitching_df/batting_df/
        # statcast_df) are gone — their extractors were leak-fed and removed.
        queries = {
            "games_df": "SELECT * FROM mlb_games WHERE season = ANY(%s)",
            "rosters_df": "SELECT * FROM mlb_rosters WHERE season = ANY(%s)",
            "standings_df": "SELECT * FROM mlb_standings WHERE season = ANY(%s)",
            "game_pitching_df": "SELECT * FROM mlb_game_pitching WHERE season = ANY(%s)",
            "game_batting_df": "SELECT * FROM mlb_game_batting WHERE season = ANY(%s)",
            # Opening-line snapshots — same query the trainer uses
            # (train/serve parity; daily forward capture keeps today fresh).
            "odds_df": (
                "SELECT captured_at::date AS captured_date, event_id, commence_time, "
                "home_team, away_team, market_type, home_ml, away_ml, over_under "
                "FROM mlb_odds_history WHERE EXTRACT(year FROM captured_at) = ANY(%s)"
            ),
        }

        result: dict[str, Any] = {"_season": season}
        seasons = [season]
        for key, sql in queries.items():
            try:
                df = self._db.fetch_dataframe(sql, (seasons,))
                result[key] = df if df is not None else pd.DataFrame()
            except Exception:
                logger.warning("Failed to query %s for inference context", key)
                result[key] = pd.DataFrame()

        # Weather is deliberately NOT fetched at serve (MLB campaign P0):
        # the trainer never passes weather_df, so open-air weather features
        # are NaN in every training row — feeding REAL values at serve is
        # train/serve skew (the model never learned those splits). Dome
        # constants come from park metadata inside the extractor and are
        # unaffected. Re-enable only together with a training-side
        # historical-weather pipeline (fetch_historical_weather is written
        # but unwired), so train and serve see the same distribution.

        self._cached_context = result
        self._cache_time = now
        return result

    def configure(self, config: dict[str, Any]) -> None:
        """Apply configuration to this plugin.

        Recognised config keys:
            model_dir: str — Path to model artifact directory.
            season: int    — Current MLB season (e.g. 2026).
            database: dict — DB connection config passed to MLBDatabase.

        Resets the cached model so it is re-created with the new config.
        """
        self._config = config

        if "model_dir" in config:
            self._model_dir = config["model_dir"]

        db_config = config.get("database")
        if db_config:
            try:
                from sibyl.domains.mlb.db import MLBDatabase

                self._db = MLBDatabase(db_config)
            except ImportError:
                logger.warning("psycopg2 not installed — MLB database unavailable")

        # Reset model and context cache so they are re-created.
        self._model = None
        self._cached_context = {}
        self._cache_time = 0.0
        self._routing_health_at = 0.0

    def routing_health(self) -> tuple[bool, str | None]:
        now = time.monotonic()
        if now - self._routing_health_at < 60.0:
            return self._routing_health_cache
        if self._db is None:
            self._routing_health_cache = (False, "mlb_db_missing")
        else:
            try:
                # MLBDatabase has no fetch_one — this probe threw
                # AttributeError since it shipped, reporting a healthy DB as
                # mlb_db_unhealthy on every check (found during the ADR-025
                # rollout; pre-existing, non-blocking for paper trading).
                self._db.fetch_dataframe("SELECT 1")
                self._routing_health_cache = (True, None)
            except Exception as exc:  # noqa: BLE001
                self._routing_health_cache = (False, f"mlb_db_unhealthy:{type(exc).__name__}")
        self._routing_health_at = now
        return self._routing_health_cache

    def get_feature_groups(self) -> dict[str, dict]:
        """MLB-specific feature groups for the FeatureHealthChecker."""
        return {
            "pitching": {
                "prefixes": ["home_starter_", "away_starter_", "home_bullpen_", "away_bullpen_"],
                "min_count": 8,
                "critical": True,
                "source": "MLB Stats API (pitching stats)",
            },
            "batting": {
                "prefixes": ["home_team_ops", "away_team_ops", "home_team_slg", "away_team_slg"],
                "min_count": 6,
                "critical": True,
                "source": "MLB Stats API (batting stats)",
            },
            "situational": {
                "prefixes": ["home_field", "day_night", "is_doubleheader", "is_interleague"],
                "min_count": 3,
                "critical": False,
                "source": "game schedule metadata",
            },
            "momentum": {
                "prefixes": [
                    "home_win_streak",
                    "away_win_streak",
                    "home_run_diff_",
                    "away_run_diff_",
                ],
                "min_count": 4,
                "critical": False,
                "source": "historical game results",
            },
            "market": {
                "prefixes": ["opening_line", "current_line", "total_"],
                "min_count": 2,
                "critical": False,
                "source": "odds API",
            },
        }

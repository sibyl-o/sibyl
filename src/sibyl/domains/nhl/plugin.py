"""NHL domain plugin for Sibyl prediction market trading.

Registers the NHL domain (parser + model) with the DomainRegistry.
Supports KXNHLGAME-* game-level and KXNHL-* futures contracts.

Usage:
    from sibyl.domains.nhl.plugin import NHLDomainPlugin

    plugin = NHLDomainPlugin(model_dir="models/nhl_v1")
    plugin.configure({"model_dir": "models/nhl_v1", "season": 2026})
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser

logger = logging.getLogger(__name__)

_CONTEXT_TTL = 300  # 5-minute cache for supporting DataFrames
_ET = ZoneInfo("America/New_York")


def _current_nhl_season() -> int:
    """Current NHL season label = the END year of the Oct–Apr season (NHL data
    keys seasons by end year, e.g. the 2025-26 season is 2026). Months Sept–Dec
    belong to next year's season; Jan–Aug to the current year's. Used to default
    the prediction-context season when the config doesn't pin one — without it
    get_prediction_context returns no DataFrames and the model silently scores
    every contract at the neutral 0.5/0.0/6.0 stub."""
    now = datetime.now(_ET)
    return now.year + 1 if now.month >= 9 else now.year


class NHLDomainPlugin(DomainPlugin):
    """NHL domain plugin providing contract parsing and prediction model.

    Args:
        model_dir: Path to the directory containing model artifacts.
        config: Optional configuration dict.
    """

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = NHLContractParser()
        self._model: NHLPredictionModel | None = None
        self._db: Any = None
        self._cached_context: dict[str, Any] = {}
        self._cache_time: float = 0.0
        self._routing_health_cache: tuple[bool, str | None] = (False, "nhl_db_uninitialized")
        self._routing_health_at: float = 0.0
        # Auto-initialize DB from environment if psycopg2 is available
        try:
            from sibyl.domains.nhl.db import NHLDatabase

            self._db = NHLDatabase()
        except Exception:
            pass

    @property
    def name(self) -> str:
        return "nhl"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            self._model = NHLPredictionModel(
                model_dir=self._model_dir,
                db=self._db,
            )
        return self._model

    def get_parser(self) -> NHLContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return NHL prediction context including supporting DataFrames.

        Queries the DB for all supporting DataFrames needed by the feature
        extractor (games, goalie, skater, rosters, standings).
        Results are cached with a 5-minute TTL.
        """
        ctx: dict[str, Any] = {}
        # Default to the current NHL season when the config doesn't pin one
        # (paper configs never do). Previously an absent season left ctx empty
        # → zero feature DataFrames → the model scored every contract at the
        # neutral 0.5/0.0/6.0 stub silently. An explicit config season still
        # wins. Off-season the query returns empty frames → no-edge stub, no
        # garbage trade.
        season = self._config.get("season")
        if season is None:
            season = _current_nhl_season()
        ctx["season"] = season

        if self._db is not None:
            ctx.update(self._get_cached_context(season))

        return ctx

    def _get_cached_context(self, season: int) -> dict[str, Any]:
        """Query supporting DataFrames from DB, cached with TTL.

        Mirrors the MLB plugin pattern. On any query failure,
        returns an empty DataFrame for that key (graceful degradation).
        """
        now = time.monotonic()
        if (
            self._cached_context
            and self._cached_context.get("_season") == season
            and (now - self._cache_time) < _CONTEXT_TTL
        ):
            return self._cached_context

        queries = {
            "games_df": "SELECT * FROM nhl_games WHERE season = ANY(%s)",
            # ADR-025: goalie_df/skater_df (season-cumulative) no longer queried.
            "rosters_df": "SELECT * FROM nhl_rosters WHERE season = ANY(%s)",
            "standings_df": "SELECT * FROM nhl_standings WHERE season = ANY(%s)",
        }

        result: dict[str, Any] = {"_season": season}
        seasons = [season]
        for key, sql in queries.items():
            try:
                df = self._db.fetch_dataframe(sql, (seasons,))
                result[key] = df if df is not None else pd.DataFrame()
            except Exception:
                logger.warning("Failed to query %s for NHL inference context", key, exc_info=True)
                result[key] = pd.DataFrame()

        self._cached_context = result
        self._cache_time = now
        return result

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]

        db_config = config.get("database")
        if db_config:
            try:
                from sibyl.domains.nhl.db import NHLDatabase

                self._db = NHLDatabase(db_config)
            except ImportError:
                logger.warning("psycopg2 not installed — NHL database unavailable")

        self._model = None  # Force re-create with new config
        self._cached_context = {}
        self._cache_time = 0.0
        self._routing_health_at = 0.0

    def routing_health(self) -> tuple[bool, str | None]:
        now = time.monotonic()
        if now - self._routing_health_at < 60.0:
            return self._routing_health_cache
        if self._db is None:
            self._routing_health_cache = (False, "nhl_db_missing")
        else:
            try:
                # NHLDatabase has no fetch_one — same phantom-method bug as
                # the MLB probe (ADR-025): AttributeError on every check,
                # healthy DB reported as nhl_db_unhealthy.
                self._db.fetch_dataframe("SELECT 1")
                self._routing_health_cache = (True, None)
            except Exception as exc:  # noqa: BLE001
                self._routing_health_cache = (False, f"nhl_db_unhealthy:{type(exc).__name__}")
        self._routing_health_at = now
        return self._routing_health_cache

    def get_feature_groups(self) -> dict[str, dict]:
        """NHL-specific feature groups for the FeatureHealthChecker."""
        return {
            "goaltending": {
                "prefixes": ["home_starter_", "away_starter_", "home_backup_", "away_backup_"],
                "min_count": 6,
                "critical": True,
                "source": "NHL Stats API (goalie stats)",
            },
            "offense": {
                "prefixes": [
                    "home_gf_",
                    "away_gf_",
                    "home_pp_",
                    "away_pp_",
                    "home_shots_",
                    "away_shots_",
                ],
                "min_count": 4,
                "critical": True,
                "source": "NHL Stats API (team stats)",
            },
            "defense": {
                "prefixes": [
                    "home_ga_",
                    "away_ga_",
                    "home_pk_",
                    "away_pk_",
                    "home_sa_",
                    "away_sa_",
                ],
                "min_count": 4,
                "critical": True,
                "source": "NHL Stats API (team stats)",
            },
            "situational": {
                "prefixes": ["home_ice_", "rest_days_", "back_to_back"],
                "min_count": 2,
                "critical": False,
                "source": "game schedule",
            },
            "momentum": {
                "prefixes": [
                    "home_win_streak",
                    "away_win_streak",
                    "home_goal_diff_",
                    "away_goal_diff_",
                ],
                "min_count": 3,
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

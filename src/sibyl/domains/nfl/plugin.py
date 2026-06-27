"""
NFL domain plugin for Sibyl.

The first and reference implementation of the domain plugin system.
Bundles the NFL contract parser and prediction model adapter.

Usage:
    from sibyl.domains.nfl.plugin import NFLDomainPlugin
    from sibyl.domains.registry import DomainRegistry

    registry = DomainRegistry()
    registry.register(NFLDomainPlugin())
"""

from __future__ import annotations

import logging
import time
from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.parser import NFLContractParser

logger = logging.getLogger(__name__)

# NFL-specific feature groups for the FeatureHealthChecker
NFL_FEATURE_GROUPS = {
    "base_offensive": {
        "prefixes": ["home_off_", "away_off_"],
        "min_count": 40,
        "critical": True,
        "source": "mart.team_offensive_stats",
    },
    "base_defensive": {
        "prefixes": ["home_def_", "away_def_"],
        "min_count": 30,
        "critical": True,
        "source": "mart.team_defensive_stats",
    },
    "nextgen": {
        "prefixes": ["home_ngs_", "away_ngs_"],
        "min_count": 20,
        "critical": True,
        "source": "nextgen_passing/rushing/receiving",
    },
    "qbr": {
        "prefixes": ["home_qbr_", "away_qbr_"],
        "min_count": 10,
        "critical": True,
        "source": "ESPN QBR API",
    },
    "injury": {
        "prefixes": ["home_injury_", "away_injury_", "injury_"],
        "min_count": 8,
        "critical": True,
        "source": "nflreadr injuries",
    },
    "turnover_luck": {
        "prefixes": ["to_"],
        "min_count": 10,
        "critical": False,
        "source": "derived from plays",
    },
    "primetime": {
        "prefixes": ["pt_"],
        "min_count": 5,
        "critical": False,
        "source": "game schedule",
    },
    "strength_of_victory": {
        "prefixes": ["sov_"],
        "min_count": 8,
        "critical": False,
        "source": "derived from games",
    },
    "opponent_splits": {
        "prefixes": ["opp_adj_"],
        "min_count": 30,
        "critical": False,
        "source": "derived from plays (opponent-adjusted)",
    },
    "rest": {
        "prefixes": ["rest_", "is_home_", "is_away_", "home_days_", "away_days_"],
        "min_count": 4,
        "critical": False,
        "source": "game schedule",
    },
    "semantic": {
        "prefixes": ["sem_"],
        "min_count": 20,
        "critical": False,
        "source": "Ollama/MLX LLM inference",
    },
    "synthetic": {
        "prefixes": ["syn_", "mom_", "res_"],
        "min_count": 20,
        "critical": False,
        "source": "derived features",
    },
}


class NFLDomainPlugin(DomainPlugin):
    """NFL domain plugin — the reference implementation.

    Provides NFL-specific contract parsing (KXNFL-* IDs) and XGBoost
    prediction model with 386-feature extraction pipeline.
    """

    def __init__(self, model_dir: str = "", config: dict[str, Any] | None = None) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = NFLContractParser()
        self._model: NFLPredictionModel | None = None
        self._db: Any = None
        self._routing_health_cache: tuple[bool, str | None] = (False, "nfl_db_uninitialized")
        self._routing_health_at: float = 0.0
        # Auto-initialize the DB from the environment so the feature extractors
        # always have a live handle — mirrors MLBDomainPlugin/NHLDomainPlugin.
        # Without this, self._db stayed None whenever the config carried no
        # "database" key (which the paper configs never do): every db-backed
        # sub-extractor then hit "'NoneType' has no attribute fetch_one" and the
        # model silently scored on NaN-filled/default features. Must go through
        # from_env() (call-time, .env-merging) — bare NFLDatabase() hardcodes
        # password="" and won't connect where a password is required (e.g. gmk).
        # An explicit `database` key in configure() still overrides this default.
        try:
            from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

            self._db = NFLDatabase(NFLDatabaseConfig.from_env())
        except Exception as e:  # noqa: BLE001 — degrade to None, never block plugin init
            logger.warning(
                "NFL plugin: DB auto-init from env failed (%s); features will degrade", e
            )
            self._db = None

    @property
    def name(self) -> str:
        return "nfl"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            self._model = NFLPredictionModel(
                model_dir=self._model_dir,
                db=self._db,
            )
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return NFL season/week context from stored config."""
        ctx: dict[str, Any] = {}
        if "season" in self._config:
            ctx["season"] = self._config["season"]
        if "week" in self._config:
            ctx["week"] = self._config["week"]
        return ctx

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config

        if "model_dir" in config:
            self._model_dir = config["model_dir"]

        # Set up database connection if config provided
        db_config = config.get("database")
        if db_config:
            from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

            self._db = NFLDatabase(NFLDatabaseConfig.from_dict(db_config))

        # Reset model so it's re-created with new config + db
        self._model = None
        self._routing_health_at = 0.0

    def routing_health(self) -> tuple[bool, str | None]:
        now = time.monotonic()
        if now - self._routing_health_at < 60.0:
            return self._routing_health_cache
        if self._db is None:
            self._routing_health_cache = (False, "nfl_db_missing")
        else:
            try:
                self._db.fetch_one("SELECT 1")
                self._routing_health_cache = (True, None)
            except Exception as exc:  # noqa: BLE001
                self._routing_health_cache = (False, f"nfl_db_unhealthy:{type(exc).__name__}")
        self._routing_health_at = now
        return self._routing_health_cache

    def get_feature_groups(self) -> dict[str, dict]:
        """NFL-specific feature groups for the FeatureHealthChecker."""
        return NFL_FEATURE_GROUPS

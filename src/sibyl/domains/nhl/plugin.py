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
from typing import Any

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser

logger = logging.getLogger(__name__)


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
        ctx: dict[str, Any] = {}
        if "season" in self._config:
            ctx["season"] = self._config["season"]
        return ctx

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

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
from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser

logger = logging.getLogger(__name__)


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

    @property
    def name(self) -> str:
        return "mlb"

    def get_model(self) -> PredictionModel:
        """Create or return the cached MLB prediction model."""
        if self._model is None:
            self._model = MLBPredictionModel(
                model_dir=self._model_dir,
                db=self._db,
            )
        return self._model

    def get_parser(self) -> ContractParser:
        """Return the MLB contract parser."""
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return MLB season context from stored config.

        Args:
            metadata: Parsed contract metadata (unused currently — season
                is read from stored config rather than the contract ID to
                allow override for historical backtesting).

        Returns:
            dict with "season" key if configured, otherwise empty dict.
        """
        ctx: dict[str, Any] = {}
        if "season" in self._config:
            ctx["season"] = self._config["season"]
        return ctx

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

        # Reset model so it is re-created with updated model_dir / db.
        self._model = None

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
                    "home_win_streak", "away_win_streak",
                    "home_run_diff_", "away_run_diff_",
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

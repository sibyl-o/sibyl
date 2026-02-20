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

from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.mlb.model import MLBPredictionModel
from sibyl.domains.mlb.parser import MLBContractParser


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
            # MLBDatabase will be wired here in a future task once the
            # DB schema and fetcher are implemented (Task 3-5).
            pass

        # Reset model so it is re-created with updated model_dir / db.
        self._model = None

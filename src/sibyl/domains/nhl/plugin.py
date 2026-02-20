"""NHL domain plugin for Sibyl prediction market trading.

Registers the NHL domain (parser + model) with the DomainRegistry.
Supports KXNHLGAME-* game-level and KXNHL-* futures contracts.

Usage:
    from sibyl.domains.nhl.plugin import NHLDomainPlugin

    plugin = NHLDomainPlugin(model_dir="models/nhl_v1")
    plugin.configure({"model_dir": "models/nhl_v1", "season": 2026})
"""

from __future__ import annotations

from typing import Any

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.nhl.model import NHLPredictionModel
from sibyl.domains.nhl.parser import NHLContractParser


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
                model_dir=self._model_dir, db=self._db,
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
        self._model = None  # Force re-create with new config

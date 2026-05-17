"""Futures domain plugin.

Pairs the futures contract parser with the stub prediction model so the
DomainRegistry can route CME / CBOT contract IDs to this domain. The
real signal generation lives in
``sibyl.trading.futures.{tsmom_strategy,equity_index_beta_hedge}`` and
is wired into the LiveTrader via ``create_strategy("futures_overlay")``.
"""

from __future__ import annotations

from typing import Any

from sibyl.domains.base import ContractMetadata, DomainPlugin, PredictionModel
from sibyl.domains.futures.model import FuturesPredictionModel
from sibyl.domains.futures.parser import FuturesContractParser


class FuturesDomainPlugin(DomainPlugin):
    """Routes CME / CBOT futures contracts (ES, MES, ZN, …) into the system."""

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = FuturesContractParser()
        self._model: FuturesPredictionModel | None = None

    @property
    def name(self) -> str:
        return "futures"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            self._model = FuturesPredictionModel()
        return self._model

    def get_parser(self) -> FuturesContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        return {"root": metadata.extra.get("root", "")}

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]

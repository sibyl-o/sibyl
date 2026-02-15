"""
Crypto domain plugin for Sibyl.

Handles BTC/ETH binary contracts on Kalshi prediction markets.
"""

from __future__ import annotations

from typing import Any

from sibyl.domains.base import ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.crypto.parser import CryptoContractParser


class CryptoDomainPlugin(DomainPlugin):
    """Crypto domain plugin -- BTC/ETH binary contracts."""

    def __init__(self, model_dir: str = "", config: dict[str, Any] | None = None) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = CryptoContractParser()
        self._model: PredictionModel | None = None

    @property
    def name(self) -> str:
        return "crypto"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            from sibyl.domains.crypto.model import CryptoPredictionModel
            self._model = CryptoPredictionModel(model_dir=self._model_dir)
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        self._model = None

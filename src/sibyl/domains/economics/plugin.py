"""
Economics domain plugin for Sibyl.

Handles Fed rate, CPI, GDP, and payrolls binary contracts on Kalshi.
Uses FRED macro data as the primary data source.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser

logger = logging.getLogger(__name__)


class EconomicsDomainPlugin(DomainPlugin):
    """Economics domain plugin — macro indicator contracts."""

    def __init__(
        self,
        model_dir: str = "",
        config: dict[str, Any] | None = None,
        macro_data: dict[str, Any] | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._config = config or {}
        self._parser = EconomicsContractParser()
        self._model: PredictionModel | None = None
        self._macro_data = macro_data

    @property
    def name(self) -> str:
        return "economics"

    def get_model(self) -> PredictionModel:
        if self._model is None:
            from sibyl.domains.economics.model import EconomicsPredictionModel
            self._model = EconomicsPredictionModel(model_dir=self._model_dir)
        return self._model

    def get_parser(self) -> ContractParser:
        return self._parser

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return macro data context for prediction."""
        ctx: dict[str, Any] = {
            "as_of": datetime.now(UTC),
        }

        if self._macro_data is not None:
            ctx["macro"] = self._macro_data

        # Pass through any prior release info from config
        indicator = metadata.extra.get("indicator", "")
        prior_key = f"prior_{indicator.lower()}"
        if prior_key in self._config:
            ctx["prior_value"] = self._config[prior_key]
        surprise_key = f"surprise_{indicator.lower()}"
        if surprise_key in self._config:
            ctx["prior_surprise"] = self._config[surprise_key]

        return ctx

    def configure(self, config: dict[str, Any]) -> None:
        self._config = config
        if "model_dir" in config:
            self._model_dir = config["model_dir"]
        self._model = None

    def get_feature_groups(self) -> dict[str, dict]:
        """Economics-specific feature groups for the FeatureHealthChecker."""
        return {
            "rates": {
                "prefixes": ["fed_funds_rate", "yield_"],
                "min_count": 3,
                "critical": True,
                "source": "FRED API (DFF, DGS10, DGS2)",
            },
            "volatility": {
                "prefixes": ["vix"],
                "min_count": 1,
                "critical": True,
                "source": "FRED API (VIXCLS)",
            },
            "calendar": {
                "prefixes": ["days_to_", "is_fomc_", "post_fomc_"],
                "min_count": 2,
                "critical": False,
                "source": "shared FOMC/CPI calendar",
            },
            "trend": {
                "prefixes": ["dxy", "rate_trend_"],
                "min_count": 1,
                "critical": False,
                "source": "FRED API (DTWEXBGS)",
            },
        }

    def set_macro_data(self, macro: dict[str, Any]) -> None:
        """Update macro data (called by factory after FRED fetch)."""
        self._macro_data = macro

"""
Domain plugin abstractions for the Sibyl prediction market system.

Domains represent knowledge areas (NFL, crypto, politics, weather) that
produce probability estimates for prediction market contracts. Each domain
provides:

1. A PredictionModel — produces probability estimates from contract IDs
2. A ContractParser — identifies which contracts belong to this domain
3. A DomainPlugin — bundles the above for registration

The core trading system is domain-agnostic. It discovers domains at startup
via the DomainRegistry and routes contracts to the correct domain's model.

Usage:
    from sibyl.domains.base import DomainPlugin, PredictionModel, ContractParser

    class MyPlugin(DomainPlugin):
        name = "crypto"
        def get_model(self) -> PredictionModel: ...
        def get_parser(self) -> ContractParser: ...
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


class PredictionRefusedError(Exception):
    """A model declines to price a contract it knows it cannot price correctly.

    Raised from ``predict_full()`` (and so from ``predict()``) instead of returning a
    probability. It means NO prediction exists for the contract, so a caller must
    not substitute a default such as 0.5. That is why this is an exception and not a
    ``should_trade=False`` dict: several callers read ``result.get("probability", 0.5)``
    and ignore ``should_trade``, and a 0.5 is a price. The model logs the reason once
    per contract, so a caller that catches this may stay quiet.
    """

    def __init__(self, contract_id: str, reason: str) -> None:
        super().__init__(f"{contract_id}: {reason}")
        self.contract_id = contract_id
        self.reason = reason


@dataclass
class ContractMetadata:
    """Parsed metadata from a contract ID.

    Each domain's ContractParser extracts domain-specific fields.
    Common fields are defined here; domain-specific data goes in `extra`.
    """

    domain: str  # e.g., "nfl", "crypto", "politics"
    contract_type: str  # e.g., "win", "spread", "total", "binary"
    raw_id: str  # Original contract ID
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def cache_key(self) -> str:
        """Key for caching predictions related to this contract."""
        return f"{self.domain}:{self.raw_id}"


class PredictionModel(ABC):
    """Domain-specific model that produces probability estimates.

    Each domain implements this to bridge its ML models into the
    trading system. The predict() method returns a probability (0-1)
    that the YES outcome of a contract will occur.

    Models are heavy (load ML artifacts) and should be instantiated once,
    then reused across many predict() calls.
    """

    def predict(self, contract_id: str, metadata: ContractMetadata, **context: Any) -> float:
        """Produce a probability estimate for a contract.

        Delegates to ``predict_full()`` and extracts the probability.
        Subclasses should override ``predict_full()`` instead of this method.

        Returns:
            Probability (0.0-1.0) that the YES outcome occurs.
        """
        result = self.predict_full(contract_id, metadata, **context)
        return float(result.get("probability", 0.5))

    @abstractmethod
    def predict_full(
        self, contract_id: str, metadata: ContractMetadata, **context: Any
    ) -> dict[str, Any]:
        """Produce full prediction output including uncertainty.

        Returns a dict with at minimum:
        - "probability": float (0.0-1.0)
        - "confidence": float (0.0-1.0)

        Domain-specific keys (e.g., "spread", "total_points") are allowed.
        """

    def load(self) -> None:
        """Load model artifacts. Called once at startup.

        Override if your model needs to load files, connect to services, etc.
        Default: no-op.
        """

    def unload(self) -> None:
        """Release model resources. Called on shutdown.

        Default: no-op.
        """


class ContractParser(ABC):
    """Parses exchange contract IDs into domain-specific metadata.

    Each domain implements this to identify which contracts it can handle
    and extract structured information from contract ID strings.

    The DomainRegistry uses can_handle() to route contracts to the
    correct domain.
    """

    @abstractmethod
    def can_handle(self, contract_id: str) -> bool:
        """Check if this parser can handle a contract ID.

        Should be fast (regex match or prefix check). Called on every
        market data update to route contracts to domains.
        """

    @abstractmethod
    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse a contract ID into structured metadata.

        Returns None if the contract ID doesn't match expected patterns
        (even if can_handle() returned True — defensive).
        """


class DomainPlugin(ABC):
    """Registers a domain (NFL, crypto, politics) with the system.

    Each domain plugin bundles a PredictionModel and ContractParser.
    Plugins are discovered and registered at startup by the DomainRegistry.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Domain identifier (e.g., 'nfl', 'crypto', 'politics')."""

    @abstractmethod
    def get_model(self) -> PredictionModel:
        """Create or return the domain's prediction model."""

    @abstractmethod
    def get_parser(self) -> ContractParser:
        """Create or return the domain's contract parser."""

    def get_prediction_context(self, metadata: ContractMetadata) -> dict[str, Any]:
        """Return domain-specific context for predict_full().

        Called by the strategy layer before each model prediction.
        Domains override this to supply data the model needs:
        - NFL: {"season": int, "week": int}
        - Crypto: {"prices": pd.DataFrame, "as_of": datetime}

        Default: empty dict (no extra context).
        """
        return {}

    def get_feature_groups(self) -> dict[str, dict]:
        """Return feature group definitions for FeatureHealthChecker.

        Each group defines prefixes to match, minimum expected count,
        criticality (blocks trades if failed), and data source name.

        Format::

            {
                "group_name": {
                    "prefixes": ["feat_prefix_"],
                    "min_count": 5,
                    "critical": True,
                    "source": "data source description",
                },
            }

        Default: empty dict (feature health check passes through).
        Domains should override to enable health monitoring.
        """
        return {}

    def configure(self, config: dict[str, Any]) -> None:
        """Apply configuration to this plugin.

        Called by the system after registration with domain-specific
        config from the TOML config file.

        Default: no-op.
        """

    def routing_health(self) -> tuple[bool, str | None]:
        """Return whether this plugin is healthy enough for contract routing.

        The DomainRegistry consults this before accepting ``can_handle()``
        matches. Plugins with hard external dependencies (DB/API) should
        override this and fail closed when those dependencies are cold.
        """
        return True, None


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------


def _validate_feature_schema(
    model: Any,
    feature_names: list[str],
    model_name: str,
) -> bool:
    """Check XGBoost model feature count matches feature_names.

    Compares ``model.n_features_in_`` (set by XGBoost after fit) against
    the length of *feature_names* loaded from ``feature_names.json``.

    Returns True if valid (or if the check cannot be performed because
    the model lacks ``n_features_in_``).  Returns False on mismatch and
    logs a warning so operators can investigate.
    """
    expected = getattr(model, "n_features_in_", None)
    if expected is None:
        return True
    actual = len(feature_names)
    if expected != actual:
        logger.warning(
            "%s feature count mismatch: model expects %d features but feature_names.json has %d",
            model_name,
            expected,
            actual,
        )
        return False
    return True

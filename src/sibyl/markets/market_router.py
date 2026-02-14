"""
Multi-domain market router for prediction market trading.

Routes contract IDs to domain-specific strategy stacks. Two routing modes:

1. Prefix routing (fast): Match contract ID prefixes like "KXNFL-" to domains.
2. DomainRegistry routing (flexible): Use ContractParser.can_handle() to route.

Longest-prefix-first matching ensures the most specific route wins.

Usage:
    from sibyl.markets.market_router import MarketRouter, DomainConfig

    router = MarketRouter()
    router.register_domain(DomainConfig(
        domain_name="nfl",
        contract_prefix="KXNFL",
        strategy_factory=lambda: NFLDirectional(),
    ))
    strategy = router.get_strategy("KXNFL-26-AFC-KC")  # Returns NFLDirectional
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class DomainConfig:
    """Configuration for a domain-specific strategy stack."""

    domain_name: str
    contract_prefix: str  # e.g., "KXNFL", "KXNBA"
    strategy_factory: Callable[[], TradingStrategy]
    model_dir: str = ""


class MarketRouter:
    """Routes contract IDs to domain-specific strategies via prefix matching.

    Prefixes are matched longest-first so more specific prefixes win.
    Strategy instances are lazy-created from factories and cached.
    """

    def __init__(self) -> None:
        self._configs: dict[str, DomainConfig] = {}  # domain_name -> config
        self._prefix_map: list[tuple[str, str]] = []  # (prefix, domain_name), sorted longest first
        self._strategies: dict[str, TradingStrategy] = {}  # domain_name -> cached strategy

    def register_domain(self, config: DomainConfig) -> None:
        """Register a domain configuration.

        Replaces any existing registration for the same domain_name.
        """
        self._configs[config.domain_name] = config

        # Rebuild prefix map sorted by length descending (longest first)
        self._prefix_map = sorted(
            [(c.contract_prefix.upper(), name) for name, c in self._configs.items()],
            key=lambda x: len(x[0]),
            reverse=True,
        )

        logger.info(
            "Registered domain %s with prefix %s",
            config.domain_name,
            config.contract_prefix,
        )

    def route(self, contract_id: str) -> str | None:
        """Route a contract ID to a domain name.

        Returns the domain_name of the longest matching prefix, or None
        if no prefix matches.
        """
        upper_id = contract_id.upper()
        for prefix, domain_name in self._prefix_map:
            if upper_id.startswith(prefix):
                return domain_name
        return None

    def get_strategy(self, contract_id: str) -> TradingStrategy | None:
        """Get (or create) the strategy for a contract ID.

        Returns None if the contract doesn't match any registered domain.
        Strategy instances are cached per domain.
        """
        domain_name = self.route(contract_id)
        if domain_name is None:
            return None

        if domain_name not in self._strategies:
            config = self._configs[domain_name]
            self._strategies[domain_name] = config.strategy_factory()
            logger.info("Created strategy instance for domain %s", domain_name)

        return self._strategies[domain_name]

    def get_config(self, domain_name: str) -> DomainConfig | None:
        """Get configuration for a domain by name."""
        return self._configs.get(domain_name)

    def get_all_strategies(self) -> dict[str, TradingStrategy]:
        """Get all instantiated strategies."""
        return dict(self._strategies)

    @property
    def supported_domains(self) -> list[str]:
        """List of registered domain names."""
        return list(self._configs.keys())

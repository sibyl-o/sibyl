"""
Domain registry for discovering and routing contracts to domain plugins.

The registry is the central routing table: given a contract ID, it finds
the correct domain plugin (NFL, crypto, etc.) by asking each registered
parser if it can handle the ID.

Usage:
    from sibyl.domains.registry import DomainRegistry
    from sibyl.domains.nfl.plugin import NFLDomainPlugin

    registry = DomainRegistry()
    registry.register(NFLDomainPlugin())

    # Route a contract to its domain
    plugin = registry.get_plugin("KXNFL-26-WIN-KC")
    if plugin:
        model = plugin.get_model()
        prob = model.predict("KXNFL-26-WIN-KC", metadata)
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.base import ContractMetadata, ContractParser, DomainPlugin, PredictionModel

logger = logging.getLogger(__name__)


class DomainRegistry:
    """Central registry for domain plugins.

    Maintains an ordered list of plugins. When routing a contract ID,
    the first plugin whose parser returns can_handle() == True wins.
    Register more specific domains before general ones.
    """

    def __init__(self) -> None:
        self._plugins: dict[str, DomainPlugin] = {}
        self._parsers: list[tuple[str, ContractParser]] = []
        self._models: dict[str, PredictionModel] = {}

    def register(self, plugin: DomainPlugin) -> None:
        """Register a domain plugin.

        Args:
            plugin: The domain plugin to register.

        Raises:
            ValueError: If a plugin with the same name is already registered.
        """
        name = plugin.name
        if name in self._plugins:
            raise ValueError(f"Domain '{name}' is already registered")

        self._plugins[name] = plugin
        parser = plugin.get_parser()
        self._parsers.append((name, parser))
        logger.info("Registered domain plugin: %s", name)

    def add_parser(self, domain: str, parser: ContractParser) -> None:
        """Register an additional parser for an existing domain.

        Useful for adding exchange-specific parsers (e.g., Polymarket token
        parser for the crypto domain) alongside the default Kalshi parser.

        Args:
            domain: Domain name (must already be registered).
            parser: Additional contract parser.

        Raises:
            ValueError: If the domain is not registered.
        """
        if domain not in self._plugins:
            raise ValueError(f"Domain '{domain}' is not registered")
        self._parsers.append((domain, parser))
        logger.info("Added parser for domain: %s", domain)

    def get_plugin(self, contract_id: str) -> DomainPlugin | None:
        """Find the plugin that handles a contract ID.

        Returns None if no registered domain can handle the contract.
        """
        for name, parser in self._parsers:
            if parser.can_handle(contract_id):
                return self._plugins[name]
        return None

    def parse_contract(self, contract_id: str) -> ContractMetadata | None:
        """Parse a contract ID using the appropriate domain parser.

        Returns None if no domain can handle the contract.
        """
        for name, parser in self._parsers:
            if parser.can_handle(contract_id):
                return parser.parse(contract_id)
        return None

    def get_model(self, domain: str) -> PredictionModel | None:
        """Get the prediction model for a domain (lazy-loaded, cached).

        Returns None if the domain is not registered.
        """
        if domain not in self._plugins:
            return None

        if domain not in self._models:
            model = self._plugins[domain].get_model()
            model.load()
            self._models[domain] = model

        return self._models[domain]

    def get_model_for_contract(self, contract_id: str) -> PredictionModel | None:
        """Get the prediction model for a contract ID.

        Combines get_plugin() and get_model() into a single call.
        """
        plugin = self.get_plugin(contract_id)
        if plugin is None:
            return None
        return self.get_model(plugin.name)

    @property
    def registered_domains(self) -> list[str]:
        """List of registered domain names."""
        return list(self._plugins.keys())

    def configure_all(self, config: dict[str, dict[str, Any]]) -> None:
        """Apply configuration to all registered plugins.

        Args:
            config: Dict mapping domain name to domain-specific config dict.
                    e.g., {"nfl": {"model_dir": "models/nfl"}, "crypto": {...}}
        """
        for name, plugin in self._plugins.items():
            if name in config:
                plugin.configure(config[name])

    def unload_all(self) -> None:
        """Unload all cached models. Called on shutdown."""
        for model in self._models.values():
            model.unload()
        self._models.clear()

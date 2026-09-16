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
        self._models: dict[str, PredictionModel | None] = {}
        self._unhealthy_routing_domains: set[str] = set()
        self._runtime_requests: dict[str, dict[str, Any]] | None = None
        self._runtime_artifacts: dict[str, Any] = {}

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
        logger.info(
            "Registered domain plugin: %s (parser position: %d)",
            name,
            len(self._parsers) - 1,
        )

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
        logger.info("Added parser for domain '%s' (position: %d)", domain, len(self._parsers) - 1)

    def get_plugin_by_name(self, domain: str) -> DomainPlugin | None:
        """Get a plugin by its domain name (e.g., 'economics', 'crypto').

        Unlike get_plugin() which routes by contract ID pattern matching,
        this does a direct lookup by the registered domain name.
        """
        return self._plugins.get(domain)

    def get_plugin(self, contract_id: str, *, require_healthy: bool = False) -> DomainPlugin | None:
        """Find the plugin that handles a contract ID.

        Returns None if no registered domain can handle the contract.
        """
        if not contract_id or not isinstance(contract_id, str):
            return None

        for name, parser in self._parsers:
            try:
                plugin = self._plugins[name]
                if require_healthy:
                    healthy, reason = plugin.routing_health()
                    if not healthy:
                        if name not in self._unhealthy_routing_domains:
                            self._unhealthy_routing_domains.add(name)
                            logger.warning(
                                "Domain '%s' routing disabled by preflight: %s",
                                name,
                                reason or "unhealthy",
                            )
                        continue
                    self._unhealthy_routing_domains.discard(name)
                if parser.can_handle(contract_id):
                    return plugin
            except Exception:
                logger.exception("Parser error in domain '%s' for contract '%s'", name, contract_id)
        logger.debug("No domain matched contract: %s", contract_id)
        return None

    def parse_contract(
        self, contract_id: str, *, require_healthy: bool = False
    ) -> ContractMetadata | None:
        """Parse a contract ID using the appropriate domain parser.

        Returns None if no domain can handle the contract.
        """
        if not contract_id or not isinstance(contract_id, str):
            return None

        for name, parser in self._parsers:
            try:
                plugin = self._plugins[name]
                if require_healthy:
                    healthy, reason = plugin.routing_health()
                    if not healthy:
                        if name not in self._unhealthy_routing_domains:
                            self._unhealthy_routing_domains.add(name)
                            logger.warning(
                                "Domain '%s' routing disabled by preflight: %s",
                                name,
                                reason or "unhealthy",
                            )
                        continue
                    self._unhealthy_routing_domains.discard(name)
                if parser.can_handle(contract_id):
                    result = parser.parse(contract_id)
                    if result is not None:
                        return result
                    logger.warning(
                        "Parser '%s' claimed can_handle but parse returned None for '%s'",
                        name,
                        contract_id,
                    )
            except Exception:
                logger.exception("Parser error in domain '%s' for contract '%s'", name, contract_id)
        logger.debug("No domain matched contract: %s", contract_id)
        return None

    def get_model(self, domain: str) -> PredictionModel | None:
        """Get the prediction model for a domain (lazy-loaded, cached).

        Returns None if the domain is not registered or if model load failed.
        A failed load is cached as None to prevent infinite retry in hot loops.
        """
        if domain not in self._plugins:
            return None

        if domain not in self._models:
            try:
                model = self._plugins[domain].get_model()
                if self._runtime_requests is None:
                    model.load()
                else:
                    from sibyl.models.runtime_artifacts import load_runtime_model

                    self._runtime_artifacts[domain] = load_runtime_model(
                        domain, model, self._runtime_requests.get(domain, {})
                    )
                self._models[domain] = model
            except Exception:
                logger.exception("Failed to load model for domain '%s'", domain)
                self._models[domain] = None  # Sentinel — prevent infinite retry

        return self._models.get(domain)

    def enable_runtime_attestation(self, requests: dict[str, dict[str, Any]]) -> None:
        """Enable daemon load evidence before the first lazy model load."""
        if self._models:
            raise RuntimeError("Runtime attestation must be enabled before loading")
        self._runtime_requests = requests

    def runtime_model_evidence(self) -> dict[str, Any]:
        """Read loaded objects, never relabel them from current registry/disk state."""
        import copy

        return {
            domain: copy.deepcopy(self._runtime_artifacts[domain].evidence)
            if domain in self._runtime_artifacts and self._models.get(domain) is not None
            else {
                "artifact_complete": False,
                "reason": "not_loaded_or_load_failed",
                "requested": (self._runtime_requests or {}).get(domain, {}),
            }
            for domain in self.registered_domains
        }

    def get_model_for_contract(
        self, contract_id: str, *, require_healthy: bool = False
    ) -> PredictionModel | None:
        """Get the prediction model for a contract ID.

        Combines get_plugin() and get_model() into a single call.
        """
        plugin = self.get_plugin(contract_id, require_healthy=require_healthy)
        if plugin is None:
            return None
        return self.get_model(plugin.name)

    @property
    def registered_domains(self) -> list[str]:
        """List of registered domain names."""
        return list(self._plugins.keys())

    def status(self) -> dict[str, Any]:
        """Return registry health summary for diagnostics."""
        return {
            "registered_domains": list(self._plugins.keys()),
            "parser_count": len(self._parsers),
            "loaded_models": [d for d, m in self._models.items() if m is not None],
            "failed_models": [d for d, m in self._models.items() if m is None],
            "routing_disabled_domains": sorted(self._unhealthy_routing_domains),
        }

    def configure_all(self, config: dict[str, dict[str, Any]]) -> None:
        """Apply configuration to all registered plugins.

        Args:
            config: Dict mapping domain name to domain-specific config dict.
                    e.g., {"nfl": {"model_dir": "models/nfl"}, "crypto": {...}}
        """
        for name, plugin in self._plugins.items():
            if name in config:
                try:
                    plugin.configure(config[name])
                except Exception:
                    logger.exception("Failed to configure domain '%s'", name)

    def unload_all(self) -> None:
        """Unload all cached models. Called on shutdown."""
        for domain, model in self._models.items():
            if model is None:
                continue  # Sentinel from failed load
            try:
                model.unload()
            except Exception:
                logger.exception("Failed to unload model for domain '%s'", domain)
        self._models.clear()
        for artifacts in self._runtime_artifacts.values():
            artifacts.release()
        self._runtime_artifacts.clear()

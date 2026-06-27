"""Tests for domain registry — contract routing and plugin management."""

from __future__ import annotations

import pytest

from sibyl.domains.base import (
    ContractMetadata,
    ContractParser,
    DomainPlugin,
    PredictionModel,
)
from sibyl.domains.registry import DomainRegistry

# ============================================================
# Minimal test implementations
# ============================================================


class _StubModel(PredictionModel):
    """Stub model that returns fixed probability."""

    def __init__(self, prob: float = 0.55):
        self._prob = prob
        self.loaded = False

    def predict(self, contract_id, metadata, **ctx):
        return self._prob

    def predict_full(self, contract_id, metadata, **ctx):
        return {"probability": self._prob, "confidence": 0.8}

    def load(self):
        self.loaded = True

    def unload(self):
        self.loaded = False


class _StubParser(ContractParser):
    """Stub parser that matches a given prefix."""

    def __init__(self, prefix: str):
        self._prefix = prefix

    def can_handle(self, contract_id: str) -> bool:
        return contract_id.upper().startswith(self._prefix.upper())

    def parse(self, contract_id: str) -> ContractMetadata | None:
        return ContractMetadata(
            domain=self._prefix.lower(),
            contract_type="binary",
            raw_id=contract_id,
        )


class _StubPlugin(DomainPlugin):
    """Minimal domain plugin for testing."""

    def __init__(
        self,
        name: str,
        prefix: str,
        prob: float = 0.55,
        *,
        healthy: bool = True,
        health_reason: str | None = None,
    ):
        self._name = name
        self._prefix = prefix
        self._prob = prob
        self._config: dict = {}
        self._healthy = healthy
        self._health_reason = health_reason

    @property
    def name(self) -> str:
        return self._name

    def get_model(self) -> PredictionModel:
        return _StubModel(self._prob)

    def get_parser(self) -> ContractParser:
        return _StubParser(self._prefix)

    def configure(self, config):
        self._config = config

    def routing_health(self) -> tuple[bool, str | None]:
        return self._healthy, self._health_reason


# ============================================================
# Empty registry
# ============================================================


class TestEmptyRegistry:
    def test_no_domains(self):
        reg = DomainRegistry()
        assert reg.registered_domains == []

    def test_get_plugin_returns_none(self):
        reg = DomainRegistry()
        assert reg.get_plugin("ANYTHING") is None

    def test_parse_contract_returns_none(self):
        reg = DomainRegistry()
        assert reg.parse_contract("ANYTHING") is None

    def test_get_model_unknown_domain(self):
        reg = DomainRegistry()
        assert reg.get_model("nfl") is None


# ============================================================
# Registration
# ============================================================


class TestRegistration:
    def test_register_single(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        assert reg.registered_domains == ["nfl"]

    def test_register_multiple(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        reg.register(_StubPlugin("crypto", "KXCRYPTO"))
        assert set(reg.registered_domains) == {"nfl", "crypto"}

    def test_duplicate_raises(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        with pytest.raises(ValueError, match="already registered"):
            reg.register(_StubPlugin("nfl", "KXNFL"))


# ============================================================
# Routing
# ============================================================


class TestRouting:
    def test_routes_to_correct_domain(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        reg.register(_StubPlugin("nba", "KXNBA"))
        plugin = reg.get_plugin("KXNFL-26-WIN-KC")
        assert plugin is not None
        assert plugin.name == "nfl"

    def test_routes_second_domain(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        reg.register(_StubPlugin("nba", "KXNBA"))
        plugin = reg.get_plugin("KXNBA-26-FINALS")
        assert plugin is not None
        assert plugin.name == "nba"

    def test_unknown_contract_returns_none(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        assert reg.get_plugin("KXMLB-26-NYY") is None

    def test_parse_contract_returns_metadata(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        meta = reg.parse_contract("KXNFL-26-WIN-KC")
        assert meta is not None
        assert meta.raw_id == "KXNFL-26-WIN-KC"

    def test_unhealthy_domain_is_skipped_for_routing(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL", healthy=False, health_reason="db_down"))
        assert reg.get_plugin("KXNFL-26-WIN-KC") is not None
        assert reg.get_plugin("KXNFL-26-WIN-KC", require_healthy=True) is None

    def test_status_includes_routing_disabled_domains(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL", healthy=False, health_reason="db_down"))
        reg.get_plugin("KXNFL-26-WIN-KC", require_healthy=True)
        status = reg.status()
        assert status["routing_disabled_domains"] == ["nfl"]


# ============================================================
# Model management
# ============================================================


class TestModelManagement:
    def test_get_model_loads_on_first_call(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        model = reg.get_model("nfl")
        assert model is not None
        assert model.loaded

    def test_get_model_cached(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        m1 = reg.get_model("nfl")
        m2 = reg.get_model("nfl")
        assert m1 is m2

    def test_get_model_for_contract(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL", prob=0.65))
        model = reg.get_model_for_contract("KXNFL-26-WIN-KC")
        assert model is not None
        meta = ContractMetadata(domain="nfl", contract_type="win", raw_id="test")
        assert model.predict("test", meta) == 0.65

    def test_unload_all(self):
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        model = reg.get_model("nfl")
        assert model.loaded
        reg.unload_all()
        assert not model.loaded


# ============================================================
# Configuration
# ============================================================


class TestConfiguration:
    def test_configure_all(self):
        reg = DomainRegistry()
        p = _StubPlugin("nfl", "KXNFL")
        reg.register(p)
        reg.configure_all({"nfl": {"model_dir": "/tmp/nfl"}})
        assert p._config == {"model_dir": "/tmp/nfl"}

    def test_configure_ignores_unknown(self):
        """Config for unregistered domain is silently ignored."""
        reg = DomainRegistry()
        reg.register(_StubPlugin("nfl", "KXNFL"))
        reg.configure_all({"crypto": {"api_key": "test"}})  # No crash

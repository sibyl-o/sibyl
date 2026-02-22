"""Tests for domain plugin audit — registry routing hardening (D3).

Covers: exception handling in routing (1.1), parse fallthrough (1.2),
model load failure caching (1.3), input validation (2.1-2.2),
exception-safe unload/configure (2.3-2.4), status diagnostics (3.1).
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock

import pytest

from sibyl.domains.base import (
    ContractMetadata,
    ContractParser,
    DomainPlugin,
    PredictionModel,
)
from sibyl.domains.registry import DomainRegistry

# ============================================================
# Test fixtures — parser/model/plugin variants
# ============================================================


class _GoodParser(ContractParser):
    """Parser that matches a prefix."""

    def __init__(self, prefix: str):
        self._prefix = prefix

    def can_handle(self, contract_id: str) -> bool:
        return contract_id.startswith(self._prefix)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        return ContractMetadata(
            domain=self._prefix.lower(), contract_type="binary", raw_id=contract_id
        )


class _ExplodingParser(ContractParser):
    """Parser that raises on can_handle()."""

    def can_handle(self, contract_id: str) -> bool:
        raise RuntimeError("parser exploded")

    def parse(self, contract_id: str) -> ContractMetadata | None:
        return None


class _CanHandleTrueParseNoneParser(ContractParser):
    """Parser where can_handle=True but parse() returns None."""

    def can_handle(self, contract_id: str) -> bool:
        return True

    def parse(self, contract_id: str) -> ContractMetadata | None:
        return None


class _ParseExplodesParser(ContractParser):
    """Parser where can_handle=True but parse() raises."""

    def can_handle(self, contract_id: str) -> bool:
        return True

    def parse(self, contract_id: str) -> ContractMetadata | None:
        raise ValueError("parse failed")


class _GoodModel(PredictionModel):
    def __init__(self):
        self.loaded = False
        self.unloaded = False

    def predict(self, contract_id, metadata, **ctx):
        return 0.5

    def predict_full(self, contract_id, metadata, **ctx):
        return {"probability": 0.5, "confidence": 0.8}

    def load(self):
        self.loaded = True

    def unload(self):
        self.unloaded = True


class _ExplodingLoadModel(PredictionModel):
    """Model that raises on load()."""

    def predict(self, contract_id, metadata, **ctx):
        return 0.5

    def predict_full(self, contract_id, metadata, **ctx):
        return {"probability": 0.5}

    def load(self):
        raise FileNotFoundError("model artifact missing")

    def unload(self):
        pass


class _ExplodingUnloadModel(PredictionModel):
    """Model that raises on unload()."""

    def __init__(self):
        self.loaded = False

    def predict(self, contract_id, metadata, **ctx):
        return 0.5

    def predict_full(self, contract_id, metadata, **ctx):
        return {"probability": 0.5}

    def load(self):
        self.loaded = True

    def unload(self):
        raise RuntimeError("unload failed")


def _make_plugin(
    name: str, parser: ContractParser, model: PredictionModel | None = None
) -> DomainPlugin:
    """Create a minimal plugin with the given parser and model."""
    plugin = MagicMock(spec=DomainPlugin)
    plugin.name = name
    plugin.get_parser.return_value = parser
    plugin.get_model.return_value = model or _GoodModel()
    plugin.configure = MagicMock()
    return plugin


# ============================================================
# 1.1 — Exception in can_handle() doesn't kill routing
# ============================================================


class TestParserExceptionHandling:
    def test_exploding_parser_skipped_next_parser_used(self):
        """If first parser raises, routing continues to next parser."""
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _ExplodingParser()))
        reg.register(_make_plugin("good", _GoodParser("KX")))

        plugin = reg.get_plugin("KXTEST-123")
        assert plugin is not None
        assert plugin.name == "good"

    def test_exploding_parser_logged(self, caplog):
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _ExplodingParser()))

        with caplog.at_level(logging.ERROR):
            reg.get_plugin("KXTEST-123")

        assert "Parser error in domain 'bad'" in caplog.text

    def test_parse_contract_exploding_parser_skipped(self):
        """parse_contract also survives a parser exception."""
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _ExplodingParser()))
        reg.register(_make_plugin("good", _GoodParser("KX")))

        meta = reg.parse_contract("KXTEST-123")
        assert meta is not None
        assert meta.raw_id == "KXTEST-123"

    def test_parse_explodes_skipped(self):
        """If parse() raises after can_handle=True, routing continues."""
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _ParseExplodesParser()))
        reg.register(_make_plugin("good", _GoodParser("KX")))

        meta = reg.parse_contract("KXTEST-123")
        assert meta is not None
        assert meta.raw_id == "KXTEST-123"


# ============================================================
# 1.2 — can_handle=True but parse()=None falls through
# ============================================================


class TestParseFallthrough:
    def test_can_handle_true_parse_none_falls_through(self):
        """First parser returns None from parse(), second parser succeeds."""
        reg = DomainRegistry()
        reg.register(_make_plugin("flaky", _CanHandleTrueParseNoneParser()))
        reg.register(_make_plugin("good", _GoodParser("KX")))

        meta = reg.parse_contract("KXTEST-123")
        assert meta is not None
        assert meta.raw_id == "KXTEST-123"

    def test_can_handle_true_parse_none_logged(self, caplog):
        reg = DomainRegistry()
        reg.register(_make_plugin("flaky", _CanHandleTrueParseNoneParser()))

        with caplog.at_level(logging.WARNING):
            reg.parse_contract("KXTEST-123")

        assert "claimed can_handle but parse returned None" in caplog.text


# ============================================================
# 1.3 — Model load failure caching
# ============================================================


class TestModelLoadFailure:
    def test_failed_load_returns_none(self):
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _GoodParser("KX"), _ExplodingLoadModel()))

        model = reg.get_model("bad")
        assert model is None

    def test_failed_load_cached_no_retry(self):
        """Second call returns None without re-attempting load."""
        plugin = _make_plugin("bad", _GoodParser("KX"), _ExplodingLoadModel())
        reg = DomainRegistry()
        reg.register(plugin)

        reg.get_model("bad")
        reg.get_model("bad")
        # get_model() called once — second call uses cached None
        assert plugin.get_model.call_count == 1

    def test_failed_load_logged(self, caplog):
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _GoodParser("KX"), _ExplodingLoadModel()))

        with caplog.at_level(logging.ERROR):
            reg.get_model("bad")

        assert "Failed to load model for domain 'bad'" in caplog.text

    def test_get_model_for_contract_with_failed_model(self):
        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _GoodParser("KX"), _ExplodingLoadModel()))

        model = reg.get_model_for_contract("KXTEST-123")
        assert model is None


# ============================================================
# 2.1 — None/empty contract ID
# ============================================================


class TestInputValidation:
    @pytest.mark.parametrize("bad_input", [None, "", 0, 42, [], {}])
    def test_get_plugin_bad_input_returns_none(self, bad_input):
        reg = DomainRegistry()
        reg.register(_make_plugin("nfl", _GoodParser("KX")))
        assert reg.get_plugin(bad_input) is None

    @pytest.mark.parametrize("bad_input", [None, "", 0])
    def test_parse_contract_bad_input_returns_none(self, bad_input):
        reg = DomainRegistry()
        reg.register(_make_plugin("nfl", _GoodParser("KX")))
        assert reg.parse_contract(bad_input) is None


# ============================================================
# 2.2 — Unmatched contract debug logging
# ============================================================


class TestUnmatchedLogging:
    def test_unmatched_contract_logged_at_debug(self, caplog):
        reg = DomainRegistry()
        reg.register(_make_plugin("nfl", _GoodParser("KXNFL")))

        with caplog.at_level(logging.DEBUG):
            reg.get_plugin("UNKNOWN-CONTRACT")

        assert "No domain matched contract: UNKNOWN-CONTRACT" in caplog.text


# ============================================================
# 2.3 — unload_all exception safety
# ============================================================


class TestUnloadAllSafety:
    def test_first_model_explodes_second_still_unloaded(self):
        """unload_all continues past exceptions."""
        bad_model = _ExplodingUnloadModel()
        good_model = _GoodModel()

        reg = DomainRegistry()
        reg.register(_make_plugin("bad", _GoodParser("KXA"), bad_model))
        reg.register(_make_plugin("good", _GoodParser("KXB"), good_model))

        # Load both
        bad_model.loaded = True
        reg._models["bad"] = bad_model
        good_model.loaded = True
        reg._models["good"] = good_model

        reg.unload_all()
        assert good_model.unloaded

    def test_unload_all_skips_none_sentinel(self):
        """None sentinels from failed loads don't crash unload_all."""
        reg = DomainRegistry()
        reg.register(_make_plugin("good", _GoodParser("KX")))
        good_model = _GoodModel()
        good_model.loaded = True
        reg._models["failed"] = None  # Sentinel
        reg._models["good"] = good_model

        reg.unload_all()  # Should not raise
        assert good_model.unloaded
        assert len(reg._models) == 0


# ============================================================
# 2.4 — configure_all exception safety
# ============================================================


class TestConfigureAllSafety:
    def test_first_plugin_explodes_second_still_configured(self):
        bad_plugin = _make_plugin("bad", _GoodParser("KXA"))
        bad_plugin.configure.side_effect = RuntimeError("config failed")
        good_plugin = _make_plugin("good", _GoodParser("KXB"))

        reg = DomainRegistry()
        reg.register(bad_plugin)
        reg.register(good_plugin)

        reg.configure_all({"bad": {"x": 1}, "good": {"y": 2}})
        good_plugin.configure.assert_called_once_with({"y": 2})


# ============================================================
# 3.1 — status() diagnostics
# ============================================================


class TestStatusDiagnostics:
    def test_status_empty_registry(self):
        reg = DomainRegistry()
        s = reg.status()
        assert s["registered_domains"] == []
        assert s["parser_count"] == 0
        assert s["loaded_models"] == []
        assert s["failed_models"] == []

    def test_status_with_loaded_and_failed(self):
        reg = DomainRegistry()
        reg.register(_make_plugin("nfl", _GoodParser("KXNFL")))
        reg.register(_make_plugin("crypto", _GoodParser("KXBTC"), _ExplodingLoadModel()))

        # Load nfl (succeeds)
        reg.get_model("nfl")
        # Load crypto (fails — cached as None)
        reg.get_model("crypto")

        s = reg.status()
        assert set(s["registered_domains"]) == {"nfl", "crypto"}
        assert s["parser_count"] == 2
        assert s["loaded_models"] == ["nfl"]
        assert s["failed_models"] == ["crypto"]

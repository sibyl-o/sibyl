"""Unit tests for the futures-domain plugin + parser (ADR-003 Phase 1)."""

from __future__ import annotations

import pytest

from sibyl.domains.futures.parser import FuturesContractParser
from sibyl.domains.futures.plugin import FuturesDomainPlugin


class TestFuturesContractParser:
    """can_handle / parse cover the symbol shape TSMOMStrategy emits."""

    @pytest.fixture
    def parser(self) -> FuturesContractParser:
        return FuturesContractParser()

    @pytest.mark.parametrize(
        "contract_id, expected_root, expected_month",
        [
            ("MES26H", "MES", "H"),
            ("ES25Z", "ES", "Z"),
            ("MES5Z", "MES", "Z"),  # single-digit year (front-month roll)
            ("ZN26H", "ZN", "H"),
            ("VX26M", "VX", "M"),
            ("NQ26U", "NQ", "U"),
        ],
    )
    def test_handles_known_roots(
        self,
        parser: FuturesContractParser,
        contract_id: str,
        expected_root: str,
        expected_month: str,
    ) -> None:
        assert parser.can_handle(contract_id)
        meta = parser.parse(contract_id)
        assert meta is not None
        assert meta.domain == "futures"
        assert meta.contract_type == "futures_outright"
        assert meta.extra["root"] == expected_root
        assert meta.extra["month_code"] == expected_month

    @pytest.mark.parametrize(
        "contract_id",
        [
            "AAPL",  # plain equity — no month code
            "AAPLZ",  # unregistered root that ends in a CME code
            "KXNHL-26-BOS",  # Kalshi NHL futures (different domain)
            "BTC-USD",  # crypto
            "MES26W",  # W is not a CME month code
            "MES26",  # missing month code
            "",  # empty
        ],
    )
    def test_rejects_non_futures(
        self,
        parser: FuturesContractParser,
        contract_id: str,
    ) -> None:
        assert not parser.can_handle(contract_id)
        assert parser.parse(contract_id) is None


class TestFuturesDomainPlugin:
    def test_name(self) -> None:
        assert FuturesDomainPlugin().name == "futures"

    def test_get_parser(self) -> None:
        plugin = FuturesDomainPlugin()
        # Returns the same parser instance across calls (cheap, stateless).
        assert plugin.get_parser() is plugin.get_parser()

    def test_get_model_returns_stub(self) -> None:
        plugin = FuturesDomainPlugin()
        model = plugin.get_model()
        # Stub returns 0.5 prob + 0.0 confidence — confidence=0 ensures
        # the DirectionalStrategy gate rejects accidental probability-path
        # signals on a futures contract.
        result = model.predict_full(
            contract_id="MES26H",
            metadata=plugin.get_parser().parse("MES26H"),  # type: ignore[arg-type]
        )
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_configure_updates_model_dir(self) -> None:
        plugin = FuturesDomainPlugin()
        plugin.configure({"model_dir": "/tmp/futures"})
        assert plugin._model_dir == "/tmp/futures"

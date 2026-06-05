"""Unit tests for the futures-domain plugin + parser (ADR-003 Phase 1).

The parser must accept the **month-code-first** symbol shape the emit sites
produce (``FuturesContractRegistry.resolve()`` →
``contract_month = f"{month_code}{year:02d}"``; ``TSMOMStrategy._build_signal``
→ ``f"{root}{contract_month}"``). The round-trip test below pins the parser to
those emit sites so the year-first regression can never recur.
"""

from __future__ import annotations

from datetime import date

import pytest

from sibyl.domains.futures.parser import _KNOWN_ROOTS, FuturesContractParser
from sibyl.domains.futures.plugin import FuturesDomainPlugin
from sibyl.markets.futures_registry import FuturesContractRegistry


class TestFuturesContractParser:
    """can_handle / parse cover the symbol shape the registry + TSMOM emit."""

    @pytest.fixture
    def parser(self) -> FuturesContractParser:
        return FuturesContractParser()

    @pytest.mark.parametrize(
        "contract_id, expected_root, expected_month, expected_year",
        [
            ("MESM26", "MES", "M", "26"),  # MES, June 2026 — the contaminant shape
            ("ESZ25", "ES", "Z", "25"),  # ES, December 2025
            ("ZNH26", "ZN", "H", "26"),  # treasury
            ("NQU26", "NQ", "U", "26"),
            ("CLN26", "CL", "N", "26"),  # commodity (root added 13→35)
            ("GCM26", "GC", "M", "26"),  # metals
            ("6EM26", "6E", "M", "26"),  # FX
            ("VXM26", "VX", "M", "26"),  # VX June'26 — VX/VXM collision resolves to VX
            ("VXMN26", "VXM", "N", "26"),  # Mini-VIX root — longer root wins
        ],
    )
    def test_handles_known_roots(
        self,
        parser: FuturesContractParser,
        contract_id: str,
        expected_root: str,
        expected_month: str,
        expected_year: str,
    ) -> None:
        assert parser.can_handle(contract_id)
        meta = parser.parse(contract_id)
        assert meta is not None
        assert meta.domain == "futures"
        assert meta.contract_type == "futures_outright"
        assert meta.extra["root"] == expected_root
        assert meta.extra["month_code"] == expected_month
        assert meta.extra["year_digits"] == expected_year

    @pytest.mark.parametrize(
        "contract_id",
        [
            "AAPL",  # plain equity — no month code
            "AAPLZ",  # unregistered root that ends in a CME code
            "KXNHL-26-BOS",  # Kalshi NHL futures (different domain)
            "BTC-USD",  # crypto
            "MESW26",  # W is not a CME month code
            "MES26",  # year-first / missing month code — the OLD (buggy) shape
            "ESZ2025",  # 4-digit year
            "ESZ5",  # single-digit year (emit sites always pad to 2)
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

    def test_known_roots_match_registry(self) -> None:
        """CI lock: the hardcoded root list must equal the registry SoT.

        Fails the build if configs/futures_specs.json gains/loses a family
        without the parser being updated (prevents 13-vs-35 re-drift).
        """
        registry_roots = set(FuturesContractRegistry().all_roots())
        assert set(_KNOWN_ROOTS) == registry_roots

    def test_roundtrip_against_emit_sites(self, parser: FuturesContractParser) -> None:
        """CI lock: every root's front-month symbol (built exactly as
        TSMOMStrategy._build_signal does) must parse. Pins format + roots to
        the registry so a year-first / missing-root regression fails CI."""
        reg = FuturesContractRegistry()
        as_of = date(2026, 1, 15)
        for root in reg.all_roots():
            inst = reg.front_month(root, as_of=as_of)
            contract_id = f"{root}{inst.contract_month}"  # mirrors tsmom_strategy.py:392
            assert parser.can_handle(contract_id), (
                f"{root}: emit {contract_id!r} not recognized by parser"
            )
            meta = parser.parse(contract_id)
            assert meta is not None and meta.extra["root"] == root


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
            contract_id="MESH26",
            metadata=plugin.get_parser().parse("MESH26"),  # type: ignore[arg-type]
        )
        assert result["probability"] == 0.5
        assert result["confidence"] == 0.0

    def test_configure_updates_model_dir(self) -> None:
        plugin = FuturesDomainPlugin()
        plugin.configure({"model_dir": "/tmp/futures"})
        assert plugin._model_dir == "/tmp/futures"

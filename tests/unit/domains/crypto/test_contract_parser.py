"""Tests for ClaudeContractParser."""

from __future__ import annotations

import pytest

from sibyl.domains.crypto.llm_signals.contract_parser import (
    ClaudeContractParser,
    ContractMetadata,
    ContractParserConfig,
)


class TestContractMetadata:
    def test_defaults(self) -> None:
        m = ContractMetadata()
        assert m.underlying == ""
        assert m.contract_type == "binary"
        assert m.domain_hint == ""

    def test_frozen(self) -> None:
        m = ContractMetadata(underlying="BTC")
        with pytest.raises(AttributeError):
            m.underlying = "ETH"  # type: ignore[misc]


class TestClaudeContractParser:
    def test_parse_without_api_returns_heuristic(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            description="Will Bitcoin be above $100,000 on March 1?",
            contract_id="KXBTC-100K-MAR1",
        )
        assert isinstance(result, ContractMetadata)
        assert result.underlying == "BTC"  # heuristic from description
        assert result.contract_type == "binary"

    def test_cache_hit(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        r1 = parser.parse("Will BTC > 100k?", "TEST-001")
        r2 = parser.parse("Will BTC > 100k?", "TEST-001")
        assert r1 is r2  # same object from cache

    def test_cache_different_contracts(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        r1 = parser.parse("Will BTC > 100k?", "TEST-001")
        r2 = parser.parse("Will ETH > 5k?", "TEST-002")
        assert r1 is not r2

    def test_heuristic_detects_eth(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            "Will Ethereum trade above $5,000 by end of Q1?",
            "KXETH-5K",
        )
        assert result.underlying == "ETH"

    def test_heuristic_crypto_domain(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse("Bitcoin price above 100k", "KXBTC")
        assert result.domain_hint == "crypto"

    def test_heuristic_weather_domain(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            "Will the temperature in NYC exceed 80°F on July 4?",
            "KXTEMP-NYC",
        )
        assert result.domain_hint == "weather"

    def test_heuristic_nfl_domain(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        result = parser.parse(
            "Will the Kansas City Chiefs win Super Bowl LIX?",
            "KXNFL-SB",
        )
        assert result.domain_hint == "nfl"

    def test_save_load_cache(self, tmp_path) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        parser.parse("BTC above 100k?", "TEST-001")
        path = str(tmp_path / "cache.json")
        parser.save_cache(path)
        parser2 = ClaudeContractParser(ContractParserConfig(enabled=False))
        parser2.load_cache(path)
        result = parser2.parse("BTC above 100k?", "TEST-001")
        assert result.underlying == "BTC"

    def test_load_nonexistent_cache(self) -> None:
        parser = ClaudeContractParser(ContractParserConfig(enabled=False))
        parser.load_cache("/nonexistent/path.json")  # should not crash
        assert parser.parse("BTC above 100k?", "TEST-X").underlying == "BTC"

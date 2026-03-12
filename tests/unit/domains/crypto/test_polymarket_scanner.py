"""Tests for Polymarket crypto scanner."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from sibyl.domains.crypto.polymarket_scanner import (
    _QUESTION_PATTERN,
    PolymarketCryptoScanner,
    PolymarketCryptoScanResult,
    PolymarketCryptoScanSummary,
)

# ---------------------------------------------------------------------------
# Question regex
# ---------------------------------------------------------------------------


class TestQuestionPattern:
    def test_bitcoin_above(self):
        m = _QUESTION_PATTERN.search("Will the price of Bitcoin be above $97,000 on February 25?")
        assert m is not None
        assert m.group(1).lower() == "bitcoin"
        assert m.group(2) == "97,000"

    def test_ethereum_above(self):
        m = _QUESTION_PATTERN.search("Will the price of Ethereum be above $3,200 on March 1?")
        assert m is not None
        assert m.group(1).lower() == "ethereum"
        assert m.group(2) == "3,200"

    def test_no_be_word(self):
        m = _QUESTION_PATTERN.search("Will the price of Bitcoin above $100,000 on Jan 1?")
        assert m is not None

    def test_no_match(self):
        m = _QUESTION_PATTERN.search("Who will win the presidential election?")
        assert m is None


# ---------------------------------------------------------------------------
# ScanSummary
# ---------------------------------------------------------------------------


class TestPolymarketCryptoScanSummary:
    def test_by_asset(self):
        s = PolymarketCryptoScanSummary(
            events_searched=2,
            markets_found=3,
            markets=[
                PolymarketCryptoScanResult(
                    condition_id="a",
                    token_id_yes="1",
                    token_id_no="2",
                    question="BTC above 97000",
                    slug="btc",
                    asset="BTC",
                    strike=97000.0,
                    expiry_date="2026-02-25",
                    direction="above",
                    yes_price_cents=65,
                    no_price_cents=35,
                    volume=100,
                    active=True,
                ),
                PolymarketCryptoScanResult(
                    condition_id="b",
                    token_id_yes="3",
                    token_id_no="4",
                    question="ETH above 3200",
                    slug="eth",
                    asset="ETH",
                    strike=3200.0,
                    expiry_date="2026-03-01",
                    direction="above",
                    yes_price_cents=55,
                    no_price_cents=45,
                    volume=200,
                    active=True,
                ),
            ],
        )
        groups = s.by_asset
        assert set(groups.keys()) == {"BTC", "ETH"}
        assert len(groups["BTC"]) == 1
        assert len(groups["ETH"]) == 1


# ---------------------------------------------------------------------------
# Scanner._parse_market
# ---------------------------------------------------------------------------


class TestParseMarket:
    def _scanner(self):
        return PolymarketCryptoScanner(gamma_http=MagicMock())

    def test_basic_parse(self):
        scanner = self._scanner()
        market = {
            "question": "Will the price of Bitcoin be above $97,000 on February 25?",
            "conditionId": "0xabc",
            "clobTokenIds": ["tok_yes", "tok_no"],
            "outcomePrices": [0.65, 0.35],
            "endDate": "2026-02-25T22:00:00Z",
            "volume": "10000",
            "active": True,
            "closed": False,
        }
        event = {"slug": "bitcoin-above-97000", "title": "", "endDate": "2026-02-25T22:00:00Z"}

        result = scanner._parse_market(market, event)
        assert result is not None
        assert result.asset == "BTC"
        assert result.strike == 97000.0
        assert result.expiry_date == "2026-02-25"
        assert result.direction == "above"
        assert result.yes_price_cents == 65
        assert result.no_price_cents == 35
        assert result.volume == 10000
        assert result.active is True

    def test_ethereum_parse(self):
        scanner = self._scanner()
        market = {
            "question": "Will the price of Ethereum be above $3,200 on March 1?",
            "conditionId": "0xdef",
            "clobTokenIds": ["tok_y", "tok_n"],
            "outcomePrices": [0.55, 0.45],
            "endDate": "2026-03-01T22:00:00Z",
            "active": True,
        }
        event = {"slug": "ethereum-above-3200", "endDate": "2026-03-01T22:00:00Z"}
        result = scanner._parse_market(market, event)
        assert result is not None
        assert result.asset == "ETH"
        assert result.strike == 3200.0

    def test_string_outcome_prices(self):
        """Gamma sometimes returns outcomePrices as a JSON string."""
        scanner = self._scanner()
        market = {
            "question": "Will the price of Bitcoin be above $100,000?",
            "conditionId": "0x1",
            "clobTokenIds": ["a", "b"],
            "outcomePrices": "[0.72, 0.28]",
            "endDate": "2026-01-01T00:00:00Z",
            "active": True,
        }
        event = {"slug": "bitcoin-above-100000", "endDate": "2026-01-01T00:00:00Z"}
        result = scanner._parse_market(market, event)
        assert result is not None
        assert result.yes_price_cents == 72
        assert result.no_price_cents == 28

    def test_comma_separated_token_ids(self):
        scanner = self._scanner()
        market = {
            "question": "Will the price of Bitcoin be above $95,000?",
            "conditionId": "0x2",
            "clobTokenIds": "tok_a, tok_b",
            "outcomePrices": [0.60, 0.40],
            "endDate": "2026-02-01T00:00:00Z",
            "active": True,
        }
        event = {"slug": "bitcoin-above-95000", "endDate": "2026-02-01T00:00:00Z"}
        result = scanner._parse_market(market, event)
        assert result is not None
        assert result.token_id_yes == "tok_a"
        assert result.token_id_no == "tok_b"

    def test_non_crypto_question_returns_none(self):
        scanner = self._scanner()
        market = {
            "question": "Will Trump win the election?",
            "conditionId": "0x3",
            "clobTokenIds": ["a", "b"],
            "outcomePrices": [0.52, 0.48],
            "endDate": "2026-11-05T00:00:00Z",
            "active": True,
        }
        event = {"slug": "trump-election"}
        assert scanner._parse_market(market, event) is None

    def test_empty_question_returns_none(self):
        scanner = self._scanner()
        market = {"conditionId": "0x4"}
        event = {}
        assert scanner._parse_market(market, event) is None

    def test_no_prices_returns_none(self):
        scanner = self._scanner()
        market = {
            "question": "Will the price of Bitcoin be above $90,000?",
            "conditionId": "0x5",
            "clobTokenIds": ["a", "b"],
            "endDate": "2026-01-01T00:00:00Z",
            "active": True,
        }
        event = {"slug": "btc-above-90000", "endDate": "2026-01-01T00:00:00Z"}
        assert scanner._parse_market(market, event) is None

    def test_closed_market_not_active(self):
        scanner = self._scanner()
        market = {
            "question": "Will the price of Bitcoin be above $80,000?",
            "conditionId": "0x6",
            "clobTokenIds": ["a", "b"],
            "outcomePrices": [0.95, 0.05],
            "endDate": "2025-01-01T00:00:00Z",
            "active": False,
            "closed": True,
        }
        event = {"slug": "bitcoin-above-80000", "endDate": "2025-01-01T00:00:00Z"}
        result = scanner._parse_market(market, event)
        assert result is not None
        assert result.active is False

    def test_best_bid_ask_fallback(self):
        scanner = self._scanner()
        market = {
            "question": "Will the price of Bitcoin be above $92,000?",
            "conditionId": "0x7",
            "clobTokenIds": ["a", "b"],
            "bestBid": "0.60",
            "bestAsk": "0.64",
            "endDate": "2026-01-15T00:00:00Z",
            "active": True,
        }
        event = {"slug": "bitcoin-above-92000", "endDate": "2026-01-15T00:00:00Z"}
        result = scanner._parse_market(market, event)
        assert result is not None
        assert result.yes_price_cents == 62  # (60+64)/2 = 62


# ---------------------------------------------------------------------------
# Full scan (mocked HTTP)
# ---------------------------------------------------------------------------


class TestScannerScan:
    @pytest.mark.asyncio
    async def test_scan_with_mocked_responses(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)

        btc_response = MagicMock()
        btc_response.json.return_value = [
            {
                "slug": "bitcoin-above-97000-on-feb-25",
                "endDate": "2026-02-25T22:00:00Z",
                "title": "Bitcoin above $97,000",
                "markets": [
                    {
                        "question": "Will the price of Bitcoin be above $97,000 on February 25?",
                        "conditionId": "0xabc",
                        "clobTokenIds": ["tok1", "tok2"],
                        "outcomePrices": [0.65, 0.35],
                        "endDate": "2026-02-25T22:00:00Z",
                        "volume": "5000",
                        "active": True,
                    }
                ],
            }
        ]
        btc_response.raise_for_status = MagicMock()

        eth_response = MagicMock()
        eth_response.json.return_value = []
        eth_response.raise_for_status = MagicMock()

        mock_http.get = AsyncMock(side_effect=[btc_response, eth_response])

        scanner = PolymarketCryptoScanner(gamma_http=mock_http)
        summary = await scanner.scan()

        assert summary.events_searched == 1
        assert summary.markets_found == 1
        assert len(summary.markets) == 1
        assert summary.markets[0].asset == "BTC"
        assert summary.markets[0].yes_price_cents == 65

    @pytest.mark.asyncio
    async def test_scan_handles_api_error(self):
        mock_http = AsyncMock(spec=httpx.AsyncClient)
        mock_http.get = AsyncMock(side_effect=httpx.HTTPError("API down"))

        scanner = PolymarketCryptoScanner(gamma_http=mock_http)
        summary = await scanner.scan()

        assert summary.events_searched == 0
        assert summary.markets_found == 0

"""Tests for PolymarketDomainClassifier — regex + Gamma API domain classification."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.polymarket_domain_classifier import (
    PolymarketDomainClassifier,
)


@pytest.fixture
def classifier() -> PolymarketDomainClassifier:
    return PolymarketDomainClassifier()


# ── Crypto ─────────────────────────────────────────────────────────


class TestCryptoClassification:
    def test_bitcoin_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will Bitcoin reach $100K?") == "crypto"

    def test_ethereum_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("ETH above $5000 by June") == "crypto"

    def test_defi_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will DeFi TVL exceed $200B?") == "crypto"

    def test_solana_slug(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Price prediction", "solana-price-above") == "crypto"

    def test_nft_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will NFT market volume recover?") == "crypto"


# ── Economics ──────────────────────────────────────────────────────


class TestEconomicsClassification:
    def test_fed_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will the Fed cut rates in March?") == "economics"

    def test_cpi_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("CPI above 3.5% for February") == "economics"

    def test_gdp_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("GDP growth above 2% in Q1") == "economics"

    def test_inflation_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will inflation exceed 4%?") == "economics"

    def test_unemployment_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Unemployment rate below 4%") == "economics"

    def test_tariff_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will tariff policy change?") == "economics"


# ── Politics ───────────────────────────────────────────────────────


class TestPoliticsClassification:
    def test_election_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Who will win the 2028 election?") == "politics"

    def test_trump_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will Trump sign executive order?") == "politics"

    def test_congress_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will Congress pass the bill?") == "politics"

    def test_senate_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Senate confirmation vote") == "politics"


# ── Sports ─────────────────────────────────────────────────────────


class TestSportsClassification:
    def test_nfl_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Super Bowl winner 2027") == "nfl"

    def test_mlb_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("World Series champions") == "mlb"

    def test_nhl_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Stanley Cup winner") == "nhl"

    def test_nfl_keyword(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Chiefs to win AFC") == "nfl"


# ── Weather ────────────────────────────────────────────────────────


class TestWeatherClassification:
    def test_temperature_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Temperature above 100F in Phoenix") == "weather"

    def test_hurricane_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Hurricane to make landfall") == "weather"

    def test_snow_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Snow accumulation in NYC") == "weather"


# ── Equities ───────────────────────────────────────────────────────


class TestEquitiesClassification:
    def test_stock_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Apple stock above $200") == "equities"

    def test_sp500_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("S&P 500 to hit 6000") == "equities"

    def test_nasdaq_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Nasdaq all-time high") == "equities"

    def test_earnings_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Tesla earnings beat estimates") == "equities"


# ── Entertainment ──────────────────────────────────────────────────


class TestEntertainmentClassification:
    def test_oscar_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Best Picture Oscar winner") == "entertainment"

    def test_grammy_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Grammy Album of the Year") == "entertainment"

    def test_box_office_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Box office weekend total") == "entertainment"


# ── General / Unmatched ───────────────────────────────────────────


class TestGeneralClassification:
    def test_ambiguous_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("Will X happen by Y date?") == "general"

    def test_empty_title(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("") == "general"

    def test_slug_fallback(self, classifier: PolymarketDomainClassifier) -> None:
        # Title is ambiguous, slug has keyword
        assert classifier.classify("Price prediction", "bitcoin-100k") == "crypto"


# ── Priority / Edge Cases ─────────────────────────────────────────


class TestPriorityAndEdgeCases:
    def test_case_insensitive(self, classifier: PolymarketDomainClassifier) -> None:
        assert classifier.classify("BITCOIN price above $100k") == "crypto"

    def test_sports_over_politics(self, classifier: PolymarketDomainClassifier) -> None:
        """Sports-specific keywords should match before generic politics."""
        assert classifier.classify("NFL draft picks") == "nfl"

    def test_cache_operations(self, classifier: PolymarketDomainClassifier) -> None:
        classifier._gamma_cache["test_token"] = ("crypto", 0.0)
        classifier.clear_cache()
        assert len(classifier._gamma_cache) == 0


# ── Enriched classification (async) ───────────────────────────────


class TestEnrichedClassification:
    @pytest.mark.asyncio
    async def test_enriched_regex_hit(self, classifier: PolymarketDomainClassifier) -> None:
        """Should return regex result without hitting Gamma API."""
        result = await classifier.classify_enriched(
            token_id="tok1",
            market_title="Bitcoin above $100K",
        )
        assert result == "crypto"

    @pytest.mark.asyncio
    async def test_enriched_no_client(self, classifier: PolymarketDomainClassifier) -> None:
        """With no client and ambiguous title, should return general."""
        result = await classifier.classify_enriched(
            token_id="tok2",
            market_title="Will X happen?",
        )
        assert result == "general"

    @pytest.mark.asyncio
    async def test_enriched_cache_hit(self, classifier: PolymarketDomainClassifier) -> None:
        """Should return cached result without API call."""
        import time

        classifier._gamma_cache["tok3"] = ("politics", time.monotonic())
        result = await classifier.classify_enriched(
            token_id="tok3",
            market_title="Will X happen?",
        )
        assert result == "politics"

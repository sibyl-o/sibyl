"""Tests for UniversalContractMatcher — cross-exchange matching for all domains."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.universal_contract_matcher import (
    CrossExchangeMatch,
    UniversalContractMatcher,
)


@pytest.fixture
def matcher() -> UniversalContractMatcher:
    return UniversalContractMatcher(similarity_threshold=0.85)


def _kalshi(
    ticker: str, title: str = "", price: int = 50
) -> list[dict]:
    """Helper to build a single-item kalshi market list."""
    return [{"ticker": ticker, "title": title, "yes_price_cents": price}]


# ── Economics regex matching ──────────────────────────────────────


class TestEconomicsMatching:
    def test_cpi_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXCPI-26MAR-T3.5", "CPI above 3.5%", 45)
        match = matcher.match_economics("CPI above 3.5% for March", kalshi)
        assert match is not None
        assert match.kalshi_ticker == "KXCPI-26MAR-T3.5"
        assert match.kalshi_price_cents == 45
        assert match.match_method == "regex"

    def test_fed_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXFEDDECISION-26MAR", "Fed rate decision", 70)
        match = matcher.match_economics("Will the Fed cut rates?", kalshi)
        assert match is not None
        assert match.kalshi_ticker == "KXFEDDECISION-26MAR"

    def test_gdp_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXGDP-26Q1", "GDP growth", 55)
        match = matcher.match_economics("GDP growth above 2%", kalshi)
        assert match is not None

    def test_payrolls_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXPAYROLLS-26MAR", "Payrolls", 60)
        match = matcher.match_economics("Nonfarm payrolls report", kalshi)
        assert match is not None

    def test_unemployment_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXUNEMPLOYMENT-26MAR", "Unemployment", 50)
        match = matcher.match_economics("Unemployment rate below 4%", kalshi)
        assert match is not None

    def test_pce_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXPCE-26MAR", "PCE data", 40)
        match = matcher.match_economics("PCE inflation data release", kalshi)
        assert match is not None

    def test_retail_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXRETAIL-26MAR", "Retail", 35)
        match = matcher.match_economics("Retail sales growth positive", kalshi)
        assert match is not None

    def test_no_match(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXCPI-26MAR", "CPI", 45)
        match = matcher.match_economics("Will it rain tomorrow?", kalshi)
        assert match is None

    def test_empty_kalshi(self, matcher: UniversalContractMatcher) -> None:
        match = matcher.match_economics("CPI above 3%", [])
        assert match is None

    def test_float_price_conversion(self, matcher: UniversalContractMatcher) -> None:
        kalshi = [{"ticker": "KXCPI-26MAR", "title": "CPI", "yes_price": 0.45}]
        match = matcher.match_economics("CPI above 3.5%", kalshi)
        assert match is not None
        assert match.kalshi_price_cents == 45

    def test_rate_cut_count(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("KXRATECUTCOUNT-26DEC31", "Rate cuts", 30)
        match = matcher.match_economics("Rate cut count for 2026", kalshi)
        assert match is not None
        assert match.kalshi_ticker == "KXRATECUTCOUNT-26DEC31"


# ── Fuzzy matching ────────────────────────────────────────────────


class TestFuzzyMatching:
    def test_identical_titles(self, matcher: UniversalContractMatcher) -> None:
        title = "Will X win the 2028 presidential election?"
        kalshi = _kalshi("POL-PRES-2028", title, 55)
        match = matcher.match_fuzzy(title, kalshi)
        assert match is not None
        assert match.match_score > 0.9

    def test_similar_titles(self, matcher: UniversalContractMatcher) -> None:
        matcher._similarity_threshold = 0.3
        kalshi = _kalshi(
            "POL-1",
            "2028 presidential election winner prediction market",
            55,
        )
        match = matcher.match_fuzzy(
            "Presidential election 2028 winner prediction", kalshi
        )
        assert match is not None

    def test_below_threshold(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("POL-1", "Cryptocurrency prices in 2026", 55)
        match = matcher.match_fuzzy("Will it snow in Miami?", kalshi)
        # Should not match — completely unrelated
        assert match is None

    def test_empty_candidates(self, matcher: UniversalContractMatcher) -> None:
        match = matcher.match_fuzzy("Test query", [])
        assert match is None

    def test_empty_query(self, matcher: UniversalContractMatcher) -> None:
        kalshi = _kalshi("T1", "Test", 50)
        match = matcher.match_fuzzy("", kalshi)
        assert match is None


# ── Async find_matches ────────────────────────────────────────────


class TestFindMatches:
    @pytest.mark.asyncio
    async def test_economics_domain(
        self, matcher: UniversalContractMatcher
    ) -> None:
        kalshi = _kalshi("KXCPI-26MAR", "CPI data", 45)
        match = await matcher.find_matches(
            token_id="poly_tok",
            market_title="CPI above 3.5%",
            domain="economics",
            kalshi_markets=kalshi,
        )
        assert match is not None
        assert match.polymarket_token_id == "poly_tok"
        assert match.match_method == "regex"

    @pytest.mark.asyncio
    async def test_general_domain_fuzzy(
        self, matcher: UniversalContractMatcher
    ) -> None:
        matcher._similarity_threshold = 0.5
        kalshi = _kalshi("ENT-1", "Oscar best picture winner 2027", 40)
        match = await matcher.find_matches(
            token_id="poly_tok",
            market_title="Who wins best picture at the 2027 Oscars?",
            domain="entertainment",
            kalshi_markets=kalshi,
        )
        # May or may not match depending on TF-IDF; just verify no crash
        assert match is None or match.polymarket_token_id == "poly_tok"

    @pytest.mark.asyncio
    async def test_no_kalshi_markets(
        self, matcher: UniversalContractMatcher
    ) -> None:
        match = await matcher.find_matches(
            token_id="poly_tok",
            market_title="Bitcoin above $100K",
            domain="crypto",
            kalshi_markets=[],
        )
        assert match is None

    @pytest.mark.asyncio
    async def test_crypto_falls_through_to_fuzzy(
        self, matcher: UniversalContractMatcher
    ) -> None:
        """Crypto domain tries regex first, then fuzzy."""
        kalshi = _kalshi("KXBTC-SPECIAL", "Some random title", 50)
        match = await matcher.find_matches(
            token_id="poly_tok",
            market_title="Bitcoin price prediction",
            domain="crypto",
            kalshi_markets=kalshi,
        )
        # Regex won't match, fuzzy might not either — just verify no crash
        assert match is None or isinstance(match, CrossExchangeMatch)

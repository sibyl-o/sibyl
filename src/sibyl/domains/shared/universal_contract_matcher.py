"""Cross-exchange contract matching for all Sibyl domains.

Extends the crypto-only ContractMatcher to handle economics, politics,
and other domains. Uses domain-specific matching strategies:
  - crypto: CanonicalContract matching (existing ContractMatcher)
  - economics: regex parser (KXCPI, KXFED patterns -> Kalshi ticker)
  - general: EmbeddingSimilarity TF-IDF title matching (score > 0.85)

Usage:
    matcher = UniversalContractMatcher()
    matches = await matcher.find_matches(poly_signal, kalshi_markets)
    # Returns {exchange: contract_id} for the same event
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class CrossExchangeMatch:
    """A match of the same event across exchanges."""

    polymarket_token_id: str
    kalshi_ticker: str | None = None
    kalshi_price_cents: int | None = None
    match_method: str = ""  # "exact", "regex", "fuzzy"
    match_score: float = 1.0  # 0-1, confidence of match


# Economics: patterns that map Polymarket titles to Kalshi tickers
_ECON_KALSHI_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # CPI
    (
        re.compile(r"cpi.*?(above|over|exceed|higher)\s+(\d+\.?\d*)%", re.IGNORECASE),
        "KXCPI",
    ),
    (
        re.compile(r"core\s+cpi", re.IGNORECASE),
        "KXCPI",
    ),
    # Fed rate decisions
    (
        re.compile(r"(fed|fomc).*(cut|hike|hold|raise|lower)", re.IGNORECASE),
        "KXFEDDECISION",
    ),
    (
        re.compile(r"rate\s+cut.*?(count|number|how\s+many)", re.IGNORECASE),
        "KXRATECUTCOUNT",
    ),
    # GDP
    (
        re.compile(r"\bgdp\b.*?(growth|contract|positive|negative)", re.IGNORECASE),
        "KXGDP",
    ),
    # Unemployment / Payrolls
    (
        re.compile(r"(payroll|nonfarm|non-farm|jobs\s+report)", re.IGNORECASE),
        "KXPAYROLLS",
    ),
    (
        re.compile(r"unemployment\s+rate", re.IGNORECASE),
        "KXUNEMPLOYMENT",
    ),
    # PCE
    (
        re.compile(r"\bpce\b", re.IGNORECASE),
        "KXPCE",
    ),
    # Retail sales
    (
        re.compile(r"retail\s+sales", re.IGNORECASE),
        "KXRETAIL",
    ),
]


class UniversalContractMatcher:
    """Match contracts across exchanges for all domains.

    Domain routing:
      - crypto: delegates to the existing crypto ContractMatcher
      - economics: regex-based Polymarket title -> Kalshi prefix matching
      - general/other: TF-IDF fuzzy matching on market titles
    """

    def __init__(
        self,
        similarity_threshold: float = 0.85,
    ) -> None:
        self._similarity_threshold = similarity_threshold
        self._embedding_sim: Any = None  # lazy-loaded

    def _get_embedding_sim(self) -> Any:
        """Lazy-load EmbeddingSimilarity to avoid import cost."""
        if self._embedding_sim is None:
            from sibyl.domains.crypto.embedding_similarity import EmbeddingSimilarity

            self._embedding_sim = EmbeddingSimilarity()
        return self._embedding_sim

    def match_economics(
        self,
        market_title: str,
        kalshi_markets: list[dict[str, Any]],
    ) -> CrossExchangeMatch | None:
        """Match a Polymarket economics title to Kalshi markets.

        Uses regex patterns to identify the Kalshi event prefix,
        then searches kalshi_markets for matching tickers.
        """
        matched_prefix = None
        for pattern, prefix in _ECON_KALSHI_PATTERNS:
            if pattern.search(market_title):
                matched_prefix = prefix
                break

        if matched_prefix is None:
            return None

        # Search kalshi markets for matching prefix
        for market in kalshi_markets:
            ticker = market.get("ticker", "")
            if ticker.startswith(matched_prefix):
                price = market.get("yes_price_cents", market.get("yes_price", 0))
                if isinstance(price, float) and price < 1.0:
                    price = int(price * 100)
                return CrossExchangeMatch(
                    polymarket_token_id="",  # filled by caller
                    kalshi_ticker=ticker,
                    kalshi_price_cents=int(price),
                    match_method="regex",
                    match_score=0.90,
                )

        return None

    def match_fuzzy(
        self,
        market_title: str,
        kalshi_markets: list[dict[str, Any]],
    ) -> CrossExchangeMatch | None:
        """Fuzzy match via TF-IDF cosine similarity on titles.

        Returns match only if similarity exceeds threshold (default 0.85).
        """
        if not kalshi_markets or not market_title:
            return None

        sim = self._get_embedding_sim()
        kalshi_titles = [m.get("title", m.get("subtitle", "")) for m in kalshi_markets]
        best_idx, best_score = sim.find_best_match(market_title, kalshi_titles)

        if best_idx < 0 or best_score < self._similarity_threshold:
            return None

        market = kalshi_markets[best_idx]
        price = market.get("yes_price_cents", market.get("yes_price", 0))
        if isinstance(price, float) and price < 1.0:
            price = int(price * 100)

        return CrossExchangeMatch(
            polymarket_token_id="",
            kalshi_ticker=market.get("ticker", ""),
            kalshi_price_cents=int(price),
            match_method="fuzzy",
            match_score=best_score,
        )

    async def find_matches(
        self,
        token_id: str,
        market_title: str,
        domain: str,
        kalshi_markets: list[dict[str, Any]],
    ) -> CrossExchangeMatch | None:
        """Find cross-exchange match for a Polymarket signal.

        Routes to domain-specific matching:
          - economics: regex pattern matching
          - crypto: regex matching (same as economics path for now)
          - other: fuzzy TF-IDF matching

        Args:
            token_id: Polymarket token ID
            market_title: Human-readable market title
            domain: Classified domain of the market
            kalshi_markets: List of Kalshi market dicts with ticker/title/price

        Returns:
            CrossExchangeMatch or None if no match found
        """
        match: CrossExchangeMatch | None = None

        if domain == "economics":
            match = self.match_economics(market_title, kalshi_markets)
        elif domain in ("crypto", "weather"):
            # These have structured contract IDs — try regex first
            match = self.match_economics(market_title, kalshi_markets)
            if match is None:
                match = self.match_fuzzy(market_title, kalshi_markets)
        else:
            # politics, entertainment, general — use fuzzy
            match = self.match_fuzzy(market_title, kalshi_markets)

        if match is not None:
            match.polymarket_token_id = token_id

        return match

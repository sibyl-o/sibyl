"""Classify Polymarket contracts into Sibyl domains by title/slug patterns.

Two-tier classification:
  1. Regex on market title/slug (instant, no network)
  2. Gamma API tag lookup for ambiguous titles (cached 5min)

Usage:
    classifier = PolymarketDomainClassifier()
    domain = classifier.classify("Will Bitcoin reach $100K by March?")
    # -> "crypto"
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

POLYMARKET_GAMMA_API = "https://gamma-api.polymarket.com"

# Domain -> list of compiled regex patterns (case-insensitive)
_DOMAIN_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "crypto": [
        re.compile(
            r"\b(bitcoin|btc|ethereum|eth|solana|sol|crypto|defi|"
            r"blockchain|altcoin|stablecoin|usdc|usdt|tether|"
            r"binance|coinbase|ripple|xrp|cardano|ada|"
            r"dogecoin|doge|polygon|matic|avalanche|avax|"
            r"chainlink|link|uniswap|aave|makerdao|"
            r"nft|web3|dao|token|mining|halving)\b",
            re.IGNORECASE,
        ),
    ],
    "economics": [
        re.compile(
            r"\b(fed\b|federal reserve|fomc|cpi|gdp|inflation|"
            r"rate cut|rate hike|interest rate|payroll|"
            r"unemployment|jobless|retail sales|pce|"
            r"treasury|yield curve|recession|tariff|"
            r"monetary policy|quantitative|deficit|"
            r"consumer price|producer price|core inflation)\b",
            re.IGNORECASE,
        ),
    ],
    "politics": [
        re.compile(
            r"\b(president|election|congress|senate|governor|"
            r"trump|biden|harris|republican|democrat|gop|"
            r"impeach|supreme court|scotus|poll|primary|"
            r"electoral|inaugur|cabinet|veto|filibuster|"
            r"midterm|ballot|caucus|delegate|swing state|"
            r"partisan|bipartisan|legislation|bill pass)\b",
            re.IGNORECASE,
        ),
    ],
    "nfl": [
        re.compile(
            r"\b(nfl|super bowl|touchdown|quarterback|"
            r"nfc|afc|chiefs|eagles|49ers|cowboys|"
            r"packers|ravens|bills|dolphins|lions|"
            r"football|fumble|interception|sack|"
            r"passing yard|rushing yard|receiving yard)\b",
            re.IGNORECASE,
        ),
    ],
    "mlb": [
        re.compile(
            r"\b(mlb|baseball|world series|home run|"
            r"strikeout|pitcher|batting|yankees|dodgers|"
            r"astros|braves|mets|phillies|cubs|"
            r"innings?|rbi|era\b|whip\b|ops\b)\b",
            re.IGNORECASE,
        ),
    ],
    "nhl": [
        re.compile(
            r"\b(nhl|hockey|stanley cup|puck line|"
            r"hat trick|power play|goaltender|"
            r"bruins|rangers|maple leafs|canadiens|"
            r"oilers|avalanche|panthers|hurricanes)\b",
            re.IGNORECASE,
        ),
    ],
    "weather": [
        re.compile(
            r"\b(temperature|hurricane|rainfall|snow|"
            r"tornado|blizzard|drought|heat wave|"
            r"cold snap|wind speed|barometric|"
            r"noaa|weather forecast|climate|"
            r"celsius|fahrenheit|precipitation)\b",
            re.IGNORECASE,
        ),
    ],
    "equities": [
        re.compile(
            r"\b(stock|s&p.?500|nasdaq|dow jones|"
            r"earnings|ipo|market cap|share price|"
            r"bull market|bear market|"
            r"apple|google|microsoft|tesla|nvidia|"
            r"amazon|meta|alphabet|"
            r"nyse|wall street|dividend)\b",
            re.IGNORECASE,
        ),
    ],
    "entertainment": [
        re.compile(
            r"\b(oscar|grammy|emmy|tony award|"
            r"box office|netflix|disney|"
            r"billboard|album|movie|film|"
            r"tv show|streaming|celebrity|"
            r"golden globe|bafta|cannes|"
            r"academy award|best picture)\b",
            re.IGNORECASE,
        ),
    ],
}

# Priority order: more specific domains first
_DOMAIN_PRIORITY = [
    "nfl",
    "mlb",
    "nhl",
    "crypto",
    "economics",
    "weather",
    "equities",
    "politics",
    "entertainment",
]


class PolymarketDomainClassifier:
    """Classify Polymarket contracts into Sibyl domains by title/slug patterns."""

    def __init__(self) -> None:
        self._gamma_cache: dict[str, tuple[str, float]] = {}
        self._cache_ttl_s: float = 300.0  # 5 minutes

    def classify(self, market_title: str, market_slug: str = "") -> str:
        """Tier-1 regex classification. Returns domain string or 'general'.

        Checks title first, then slug. Returns the first matching domain
        based on priority order (specific sports > crypto > economics > ...).
        """
        text = f"{market_title} {market_slug}"

        for domain in _DOMAIN_PRIORITY:
            patterns = _DOMAIN_PATTERNS[domain]
            for pattern in patterns:
                if pattern.search(text):
                    return domain

        return "general"

    async def classify_enriched(
        self,
        token_id: str,
        market_title: str,
        market_slug: str = "",
        client: Any = None,
    ) -> str:
        """Tier-2: regex first, then Gamma API tag lookup for ambiguous titles.

        Falls back to 'general' if Gamma API fails or no tags match.
        Results are cached for 5 minutes by token_id.
        """
        # Try regex first
        domain = self.classify(market_title, market_slug)
        if domain != "general":
            return domain

        # Check cache
        now = time.monotonic()
        if token_id in self._gamma_cache:
            cached_domain, cached_at = self._gamma_cache[token_id]
            if now - cached_at < self._cache_ttl_s:
                return cached_domain

        # Gamma API lookup
        if client is None:
            return "general"

        try:
            url = f"{POLYMARKET_GAMMA_API}/events?slug={market_slug}&limit=1"
            resp = await client.get(url)
            resp.raise_for_status()
            data = resp.json()

            events = data if isinstance(data, list) else [data]
            if events:
                tags = events[0].get("tags", [])
                tag_text = " ".join(str(t) for t in tags)
                domain = self.classify(tag_text)

            self._gamma_cache[token_id] = (domain, now)
            return domain
        except Exception as e:
            logger.debug("Gamma API lookup failed for %s: %s", token_id[:10], e)
            self._gamma_cache[token_id] = ("general", now)
            return "general"

    def clear_cache(self) -> None:
        """Clear the Gamma API cache."""
        self._gamma_cache.clear()

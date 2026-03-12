"""Discover active crypto binary contracts on Polymarket.

Scans the Polymarket Gamma API (public, no auth) for BTC and ETH
price threshold contracts. Mirrors CryptoMarketScanner pattern.

The Gamma API endpoint is GET /events with query params for filtering.
Crypto events follow the slug pattern: "bitcoin-above-*" / "ethereum-above-*".

Polymarket only offers "above" direction — YES = above, NO = below.
Direction inversion for matching Kalshi "below" is handled by ContractMatcher.

Usage:
    import httpx
    gamma = httpx.AsyncClient(base_url="https://gamma-api.polymarket.com")
    scanner = PolymarketCryptoScanner(gamma)
    summary = await scanner.scan()
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Gamma API base URL
GAMMA_BASE_URL = "https://gamma-api.polymarket.com"

# Regex to extract asset and strike from question text
# Examples:
#   "Will the price of Bitcoin be above $97,000 on February 25?"
#   "Will the price of Ethereum be above $3,200 on March 1?"
_QUESTION_PATTERN = re.compile(
    r"price of (Bitcoin|Ethereum) (?:be )?above \$([0-9,]+)",
    re.IGNORECASE,
)

_ASSET_MAP = {
    "bitcoin": "BTC",
    "ethereum": "ETH",
}

# Slug prefixes to search for crypto events
_CRYPTO_SLUG_PREFIXES = [
    "bitcoin-above",
    "ethereum-above",
]


@dataclass
class PolymarketCryptoScanResult:
    """A discovered crypto market on Polymarket."""

    condition_id: str
    token_id_yes: str
    token_id_no: str
    question: str
    slug: str
    asset: str  # BTC, ETH
    strike: float
    expiry_date: str  # YYYY-MM-DD
    direction: str  # Always "above" for Polymarket
    yes_price_cents: int
    no_price_cents: int
    volume: int = 0
    active: bool = True


@dataclass
class PolymarketCryptoScanSummary:
    """Summary of a Polymarket crypto market scan."""

    events_searched: int = 0
    markets_found: int = 0
    markets: list[PolymarketCryptoScanResult] = field(default_factory=list)

    @property
    def by_asset(self) -> dict[str, list[PolymarketCryptoScanResult]]:
        groups: dict[str, list[PolymarketCryptoScanResult]] = {}
        for m in self.markets:
            groups.setdefault(m.asset, []).append(m)
        return groups


class PolymarketCryptoScanner:
    """Scan Polymarket Gamma API for active crypto binary contracts.

    Takes a bare httpx.AsyncClient — no PolymarketClient or auth needed.
    """

    def __init__(self, gamma_http: httpx.AsyncClient | None = None) -> None:
        self._http = gamma_http
        self._owns_client = False

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(base_url=GAMMA_BASE_URL, timeout=30.0)
            self._owns_client = True
        return self._http

    async def close(self) -> None:
        if self._owns_client and self._http is not None:
            await self._http.aclose()
            self._http = None

    async def scan(self, *, active_only: bool = True) -> PolymarketCryptoScanSummary:
        """Scan for crypto events and parse their markets.

        Args:
            active_only: If True, only return active/open markets.

        Returns:
            PolymarketCryptoScanSummary with all discovered markets.
        """
        http = await self._ensure_client()
        summary = PolymarketCryptoScanSummary()

        for prefix in _CRYPTO_SLUG_PREFIXES:
            try:
                events = await self._fetch_events(http, prefix, active_only)
            except Exception:
                logger.warning("Failed to fetch Polymarket events for prefix %s", prefix)
                continue

            for event in events:
                summary.events_searched += 1
                markets = event.get("markets", [])
                for mkt in markets:
                    result = self._parse_market(mkt, event)
                    if result is not None:
                        if not active_only or result.active:
                            summary.markets.append(result)
                            summary.markets_found += 1

        logger.info(
            "Polymarket crypto scan: %d events, %d markets",
            summary.events_searched,
            summary.markets_found,
        )
        return summary

    async def _fetch_events(
        self,
        http: httpx.AsyncClient,
        slug_prefix: str,
        active_only: bool,
    ) -> list[dict[str, Any]]:
        """Fetch events from Gamma API matching a slug prefix."""
        params: dict[str, Any] = {
            "limit": 100,
            "order": "endDate",
            "ascending": "false",
        }
        if active_only:
            params["active"] = "true"
            params["closed"] = "false"

        # Try slug-based search first
        params["slug_contains"] = slug_prefix
        resp = await http.get("/events", params=params)
        resp.raise_for_status()
        events = resp.json()

        if isinstance(events, list) and events:
            return events

        # Fallback: broader tag-based search
        del params["slug_contains"]
        params["tag"] = "crypto"
        resp = await http.get("/events", params=params)
        resp.raise_for_status()
        all_events = resp.json()
        if not isinstance(all_events, list):
            return []

        # Client-side filter by slug prefix
        return [e for e in all_events if slug_prefix in e.get("slug", "")]

    def _parse_market(
        self,
        market: dict[str, Any],
        event: dict[str, Any],
    ) -> PolymarketCryptoScanResult | None:
        """Parse a single Gamma market dict into a scan result."""
        question = market.get("question", event.get("title", ""))
        if not question:
            return None

        # Parse asset and strike from question text
        match = _QUESTION_PATTERN.search(question)
        if match is None:
            return None

        asset_name = match.group(1).lower()
        asset = _ASSET_MAP.get(asset_name)
        if asset is None:
            return None

        strike_str = match.group(2).replace(",", "")
        try:
            strike = float(strike_str)
        except ValueError:
            return None

        # Extract expiry date from endDateIso
        end_date_iso = market.get("endDate", event.get("endDate", ""))
        expiry_date = ""
        if end_date_iso and len(end_date_iso) >= 10:
            expiry_date = end_date_iso[:10]  # YYYY-MM-DD

        # Extract token IDs
        condition_id = market.get("conditionId", "")
        tokens = market.get("clobTokenIds")
        if isinstance(tokens, list) and len(tokens) >= 2:
            token_yes = tokens[0]
            token_no = tokens[1]
        elif isinstance(tokens, str):
            # Sometimes comma-separated
            parts = [t.strip() for t in tokens.split(",")]
            token_yes = parts[0] if parts else ""
            token_no = parts[1] if len(parts) > 1 else ""
        else:
            token_yes = market.get("clobTokenIds", "")
            token_no = ""

        # Prices: Gamma returns 0.0-1.0 floats
        out_price = market.get("outcomePrices")
        if isinstance(out_price, str):
            # Sometimes JSON string: "[0.65, 0.35]"
            try:
                import json

                out_price = json.loads(out_price)
            except (json.JSONDecodeError, TypeError):
                out_price = None

        if isinstance(out_price, list) and len(out_price) >= 2:
            yes_price_cents = round(float(out_price[0]) * 100)
            no_price_cents = round(float(out_price[1]) * 100)
        else:
            # Fallback: try bestBid/bestAsk or default
            best_bid = market.get("bestBid")
            best_ask = market.get("bestAsk")
            if best_bid is not None and best_ask is not None:
                mid = (float(best_bid) + float(best_ask)) / 2
                yes_price_cents = round(mid * 100)
                no_price_cents = 100 - yes_price_cents
            else:
                return None  # Can't determine price

        active = market.get("active", True) and not market.get("closed", False)
        volume = 0
        vol_raw = market.get("volume", market.get("volumeNum", 0))
        if vol_raw:
            try:
                volume = int(float(vol_raw))
            except (ValueError, TypeError):
                pass

        return PolymarketCryptoScanResult(
            condition_id=condition_id,
            token_id_yes=str(token_yes),
            token_id_no=str(token_no),
            question=question,
            slug=event.get("slug", ""),
            asset=asset,
            strike=strike,
            expiry_date=expiry_date,
            direction="above",
            yes_price_cents=yes_price_cents,
            no_price_cents=no_price_cents,
            volume=volume,
            active=active,
        )

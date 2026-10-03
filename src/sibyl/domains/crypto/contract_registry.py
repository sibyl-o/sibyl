"""Unified contract registry for cross-exchange market tracking.

In-memory registry that aggregates contract data from multiple exchanges
(Kalshi, Polymarket) and provides matched contract lookups. Not persisted —
rebuilt each session from live scanner data.

Usage:
    registry = UnifiedContractRegistry()
    registry.update_from_kalshi(kalshi_scan)
    registry.update_from_polymarket(poly_scan)
    for entry in registry.get_matched():
        print(f"{entry.canonical.match_key}: {entry.price_diff_cents}¢ diff")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sibyl.domains.crypto.contract_matcher import (
    CanonicalContract,
    kalshi_to_canonical,
    polymarket_to_canonical,
)

if TYPE_CHECKING:
    from sibyl.domains.crypto.market_scanner import CryptoScanSummary
    from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanSummary

logger = logging.getLogger(__name__)


@dataclass
class ExchangeContractInfo:
    """Contract data from a single exchange.

    Attributes:
        exchange: Exchange name ("kalshi" or "polymarket").
        contract_id: Exchange-specific contract identifier.
        price_yes_cents: YES price in cents.
        price_no_cents: NO price in cents.
        volume: Trading volume.
        spread_cents: Bid-ask spread in cents (0 if unavailable).
        settlement_source: Resolution data source (e.g., "AP", "blockchain", "BLS").
        last_updated: When this data was last refreshed.
    """

    exchange: str
    contract_id: str
    price_yes_cents: int
    price_no_cents: int
    volume: int | None = 0  # None: the venue sent no readable count (#2473)
    spread_cents: int = 0
    settlement_source: str = ""
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class UnifiedContractEntry:
    """A contract tracked across exchanges.

    Attributes:
        canonical: The canonical contract identity.
        exchanges: Dict of exchange name → ExchangeContractInfo.
    """

    canonical: CanonicalContract
    exchanges: dict[str, ExchangeContractInfo] = field(default_factory=dict)

    @property
    def price_diff_cents(self) -> int | None:
        """Price difference (Kalshi YES - Polymarket YES) in cents.

        Returns None if not available on both exchanges.
        """
        kalshi = self.exchanges.get("kalshi")
        poly = self.exchanges.get("polymarket")
        if kalshi is None or poly is None:
            return None
        return kalshi.price_yes_cents - poly.price_yes_cents

    @property
    def is_matched(self) -> bool:
        """True if this contract has data from at least 2 exchanges."""
        return len(self.exchanges) >= 2

    @property
    def settlement_sources_differ(self) -> bool:
        """True if both exchanges have known but different settlement sources."""
        sources = [
            info.settlement_source for info in self.exchanges.values() if info.settlement_source
        ]
        return len(sources) >= 2 and len(set(sources)) > 1


class UnifiedContractRegistry:
    """Runtime in-memory registry of contracts across exchanges.

    Aggregates Kalshi and Polymarket scan results into a unified view
    keyed by canonical contract identity. Handles direction inversion
    for Kalshi "below" contracts matched against Polymarket "above".
    """

    def __init__(self) -> None:
        self._entries: dict[str, UnifiedContractEntry] = {}
        # Reverse index: exchange contract ID → canonical match key
        self._exchange_id_map: dict[str, str] = {}

    def update_from_kalshi(self, scan: CryptoScanSummary) -> int:
        """Ingest Kalshi scan results into the registry.

        Args:
            scan: CryptoScanSummary from CryptoMarketScanner.

        Returns:
            Number of contracts added/updated.
        """
        count = 0
        for market in scan.markets:
            if market.parsed is None:
                continue

            canonical = kalshi_to_canonical(market.parsed)
            if canonical is None:
                continue

            yes_price = market.yes_bid if market.yes_bid is not None else 50
            spread = 0
            if market.yes_bid is not None and market.yes_ask is not None:
                spread = market.yes_ask - market.yes_bid

            info = ExchangeContractInfo(
                exchange="kalshi",
                contract_id=market.ticker,
                price_yes_cents=yes_price,
                price_no_cents=100 - yes_price,
                volume=market.volume,
                spread_cents=max(0, spread),
            )

            key = canonical.match_key
            if key not in self._entries:
                self._entries[key] = UnifiedContractEntry(canonical=canonical)
            self._entries[key].exchanges["kalshi"] = info
            self._exchange_id_map[market.ticker] = key
            count += 1

        logger.debug("Updated %d Kalshi contracts in registry", count)
        return count

    def update_from_polymarket(self, scan: PolymarketCryptoScanSummary) -> int:
        """Ingest Polymarket scan results into the registry.

        Polymarket only has "above" direction. For matching against Kalshi
        "below" contracts, we also register the inverted entry under the
        "below" canonical key with flipped YES/NO prices.

        Args:
            scan: PolymarketCryptoScanSummary from PolymarketCryptoScanner.

        Returns:
            Number of contracts added/updated.
        """
        count = 0
        for market in scan.markets:
            if not market.active:
                continue

            canonical = polymarket_to_canonical(market)
            if canonical is None:
                continue

            info = ExchangeContractInfo(
                exchange="polymarket",
                contract_id=market.token_id_yes,
                price_yes_cents=market.yes_price_cents,
                price_no_cents=market.no_price_cents,
                volume=market.volume,
            )

            # Register under the "above" canonical key
            key = canonical.match_key
            if key not in self._entries:
                self._entries[key] = UnifiedContractEntry(canonical=canonical)
            self._entries[key].exchanges["polymarket"] = info
            self._exchange_id_map[market.token_id_yes] = key
            count += 1

            # Also register an inverted entry under the "below" canonical key
            # so Kalshi "below" contracts can match
            below_canonical = CanonicalContract(
                asset=canonical.asset,
                strike=canonical.strike,
                expiry_date=canonical.expiry_date,
                direction="below",
            )
            below_info = ExchangeContractInfo(
                exchange="polymarket",
                contract_id=market.token_id_no,
                price_yes_cents=market.no_price_cents,
                price_no_cents=market.yes_price_cents,
                volume=market.volume,
            )
            below_key = below_canonical.match_key
            if below_key not in self._entries:
                self._entries[below_key] = UnifiedContractEntry(canonical=below_canonical)
            self._entries[below_key].exchanges["polymarket"] = below_info
            self._exchange_id_map[market.token_id_no] = below_key

        logger.debug("Updated %d Polymarket contracts in registry", count)
        return count

    def get_matched(self) -> list[UnifiedContractEntry]:
        """Return all contracts available on multiple exchanges.

        Returns:
            List of UnifiedContractEntry where is_matched is True,
            sorted by absolute price difference (largest first).
        """
        matched = [e for e in self._entries.values() if e.is_matched]
        matched.sort(
            key=lambda e: abs(e.price_diff_cents or 0),
            reverse=True,
        )
        return matched

    def get_by_exchange_id(self, contract_id: str) -> UnifiedContractEntry | None:
        """Look up a contract by its exchange-specific ID.

        Args:
            contract_id: Exchange contract ID (Kalshi ticker or Poly token ID).

        Returns:
            UnifiedContractEntry or None.
        """
        key = self._exchange_id_map.get(contract_id)
        if key is None:
            return None
        return self._entries.get(key)

    def get_all(self) -> list[UnifiedContractEntry]:
        """Return all entries in the registry."""
        return list(self._entries.values())

    @property
    def count(self) -> int:
        """Total number of unique canonical contracts tracked."""
        return len(self._entries)

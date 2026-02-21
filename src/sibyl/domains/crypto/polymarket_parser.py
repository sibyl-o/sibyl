"""Contract parser for Polymarket crypto token IDs.

Unlike Kalshi tickers (which encode asset/strike/direction in the ID),
Polymarket token IDs are opaque hex strings. This parser uses a
UnifiedContractRegistry for lookups — token IDs are matched against
previously scanned market data.

Falls back to an internal cache for repeated lookups without registry.

Usage:
    from sibyl.domains.crypto.polymarket_parser import PolymarketCryptoParser

    parser = PolymarketCryptoParser(registry=registry)
    if parser.can_handle(token_id):
        meta = parser.parse(token_id)
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sibyl.domains.base import ContractMetadata, ContractParser

if TYPE_CHECKING:
    from sibyl.domains.crypto.contract_registry import UnifiedContractRegistry


class PolymarketCryptoParser(ContractParser):
    """Parses Polymarket token IDs via registry lookup.

    Token IDs are opaque (e.g., "71321044878325..." or "0xabc...") so
    they can't be parsed by regex alone. Instead, we look up the token
    in the UnifiedContractRegistry which was populated by the scanner.
    """

    def __init__(self, registry: UnifiedContractRegistry | None = None) -> None:
        self._registry = registry
        self._token_cache: dict[str, ContractMetadata] = {}

    def set_registry(self, registry: UnifiedContractRegistry) -> None:
        """Update the backing registry (e.g., after a fresh scan)."""
        self._registry = registry

    def can_handle(self, contract_id: str) -> bool:
        """Check if this token ID is a known Polymarket crypto contract."""
        if contract_id in self._token_cache:
            return True
        if self._registry is not None:
            entry = self._registry.get_by_exchange_id(contract_id)
            if entry is not None:
                poly_info = entry.exchanges.get("polymarket")
                if poly_info is not None:
                    return True
        return False

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse a Polymarket token ID into ContractMetadata.

        Returns metadata with the same `extra` fields as CryptoContractParser
        (asset, strike, expiry_*, direction) plus exchange="polymarket".
        """
        # Check cache first
        cached = self._token_cache.get(contract_id)
        if cached is not None:
            return cached

        if self._registry is None:
            return None

        entry = self._registry.get_by_exchange_id(contract_id)
        if entry is None:
            return None

        c = entry.canonical
        # Parse expiry_date string back into year/month/day
        parts = c.expiry_date.split("-")
        year = int(parts[0]) if len(parts) >= 1 else 0
        month = int(parts[1]) if len(parts) >= 2 else 0
        day = int(parts[2]) if len(parts) >= 3 else 0

        meta = ContractMetadata(
            domain="crypto",
            contract_type=f"price_{c.direction}",
            raw_id=contract_id,
            extra={
                "asset": c.asset,
                "strike": c.strike,
                "expiry_year": year,
                "expiry_month": month,
                "expiry_day": day,
                "direction": c.direction,
                "exchange": "polymarket",
                "cache_key": f"crypto:{c.asset}:{c.expiry_date}:{c.direction}{c.strike}",
            },
        )

        # Cache for O(1) repeated lookups
        self._token_cache[contract_id] = meta
        return meta

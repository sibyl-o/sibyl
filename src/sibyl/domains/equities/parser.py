"""Equities contract parser — maps stock tickers to domain metadata.

Unlike prediction market parsers that decode exchange-specific contract IDs
(KXBTC-26FEB2017-B69000), the equities parser simply validates that a
contract_id looks like a US stock ticker.

Usage:
    from sibyl.domains.equities.parser import EquitiesContractParser

    parser = EquitiesContractParser()
    if parser.can_handle("AAPL"):
        meta = parser.parse("AAPL")
        print(meta.domain)  # "equities"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# US stock tickers: 1-5 uppercase letters, optionally with a dot for share class (BRK.B)
_TICKER_PATTERN = re.compile(r"^[A-Z]{1,5}(?:\.[A-Z])?$")

# Known Kalshi/prediction market prefixes to exclude
_EXCLUDED_PREFIXES = frozenset(
    {
        "KX",
        "KXNFL",
        "KXBTC",
        "KXETH",
        "KXMLB",
        "KXNHL",
        "KXSB",
        "KXECON",
        "KXWX",
        "INX",
        "INXD",
        "INXW",
    }
)


class EquitiesContractParser(ContractParser):
    """Maps US stock tickers to equities domain metadata."""

    def can_handle(self, contract_id: str) -> bool:
        """Check if contract_id looks like a US stock ticker.

        Returns False for known prediction market prefixes.
        """
        upper = contract_id.upper().strip()
        if not upper:
            return False
        # Reject known prediction market IDs
        for prefix in _EXCLUDED_PREFIXES:
            if upper.startswith(prefix):
                return False
        return bool(_TICKER_PATTERN.match(upper))

    def parse(self, contract_id: str) -> ContractMetadata | None:
        upper = contract_id.upper().strip()
        if not _TICKER_PATTERN.match(upper):
            return None
        # Reject known prediction market prefixes (consistent with can_handle)
        for prefix in _EXCLUDED_PREFIXES:
            if upper.startswith(prefix):
                return None

        return ContractMetadata(
            domain="equities",
            contract_type="outperformance",
            raw_id=upper,
            extra={
                "ticker": upper,
                "asset_class": "equity",
                "cache_key": f"equities:{upper}",
            },
        )

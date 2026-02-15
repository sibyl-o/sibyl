"""
Crypto contract ID parser for Kalshi prediction markets.

Parses Kalshi crypto binary contract IDs:
    BTC price: KXBTC-{YY}{MM}{DD}-{DIRECTION}{STRIKE}
               e.g., KXBTC-260215-T95000 (BTC > $95,000 on Feb 15 2026)
    ETH price: KXETH-{YY}{MM}{DD}-{DIRECTION}{STRIKE}
               e.g., KXETH-260215-T3000 (ETH > $3,000 on Feb 15 2026)

Direction codes:
    T = above (over threshold)
    B = below (under threshold)

Usage:
    from sibyl.domains.crypto.parser import CryptoContractParser

    parser = CryptoContractParser()
    if parser.can_handle("KXBTC-260215-T95000"):
        meta = parser.parse("KXBTC-260215-T95000")
        print(meta.contract_type)  # "price_above"
        print(meta.extra["asset"])  # "BTC"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

CRYPTO_PREFIXES = ("KXBTC", "KXETH")

# Pattern: KXBTC-YYMMDD-T95000 or KXBTC-YYMMDD-B95000
_PRICE_PATTERN = re.compile(
    r"KX(BTC|ETH)-(\d{6})-([TB])(\d+)$", re.IGNORECASE
)

# Generic pattern for other crypto series
_GENERIC_PATTERN = re.compile(
    r"KX(BTC|ETH)-(.+)$", re.IGNORECASE
)


class CryptoContractParser(ContractParser):
    """Parses Kalshi crypto contract IDs into structured metadata."""

    def can_handle(self, contract_id: str) -> bool:
        upper = contract_id.upper()
        return any(upper.startswith(prefix) for prefix in CRYPTO_PREFIXES)

    def parse(self, contract_id: str) -> ContractMetadata | None:
        # Price threshold contracts: KXBTC-YYMMDD-T95000
        m = _PRICE_PATTERN.match(contract_id)
        if m:
            asset = m.group(1).upper()
            date_str = m.group(2)  # YYMMDD
            direction = m.group(3).upper()
            strike = int(m.group(4))

            year = 2000 + int(date_str[:2])
            month = int(date_str[2:4])
            day = int(date_str[4:6])

            contract_type = "price_above" if direction == "T" else "price_below"

            return ContractMetadata(
                domain="crypto",
                contract_type=contract_type,
                raw_id=contract_id,
                extra={
                    "asset": asset,
                    "strike": strike,
                    "expiry_year": year,
                    "expiry_month": month,
                    "expiry_day": day,
                    "direction": "above" if direction == "T" else "below",
                    "cache_key": f"crypto:{asset}:{date_str}:{direction}{strike}",
                },
            )

        # Fallback: any KXBTC/KXETH contract
        m = _GENERIC_PATTERN.match(contract_id)
        if m:
            asset = m.group(1).upper()
            suffix = m.group(2)
            return ContractMetadata(
                domain="crypto",
                contract_type="generic",
                raw_id=contract_id,
                extra={
                    "asset": asset,
                    "suffix": suffix,
                    "cache_key": f"crypto:{contract_id}",
                },
            )

        return None

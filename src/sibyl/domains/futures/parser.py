"""Contract-ID parser for CME/CBOT futures.

Matches the symbol shape ``TSMOMStrategy._build_signal`` and
``EquityIndexBetaHedge._build_signal`` emit: ``{ROOT}{CONTRACT_MONTH}``
where contract_month is ``{year_digit}{month_code}`` (e.g. ``MES25Z`` =
March-2025-expiry Micro E-mini). One- or two-digit year prefixes are
both accepted (single-digit form for the front-month roll year, two-digit
form for the back-month).

Roots are restricted to the families registered in
``configs/futures_specs.json`` so unrelated 2-4 letter equity tickers
that happen to end in a CME month code (e.g. ``AAPLZ``) are not falsely
claimed by this parser. The list is kept in sync manually because the
futures registry loads lazily and we want ``can_handle()`` to stay
synchronous-and-fast.
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# CME month codes: F=Jan, G=Feb, H=Mar, J=Apr, K=May, M=Jun, N=Jul, Q=Aug,
# U=Sep, V=Oct, X=Nov, Z=Dec. Matches MONTH_CODE_TO_MONTH in
# sibyl.markets.futures_registry — keep in sync if CME ever adds codes.
_MONTH_CODES = "FGHJKMNQUVXZ"

# Roots from configs/futures_specs.json. Kept in sync manually because
# config loads lazily and we want can_handle() to stay sync + fast.
_KNOWN_ROOTS: tuple[str, ...] = (
    "ES",
    "MES",
    "NQ",
    "MNQ",
    "RTY",
    "M2K",
    "YM",
    "MYM",  # equity indices
    "ZN",
    "ZB",
    "ZF",
    "ZT",  # treasuries
    "VX",  # vol
)

# {ROOT}{year_digits}{month_code} — e.g. ES25Z, MES5Z (single-digit year)
_CONTRACT_PATTERN = re.compile(
    rf"^(?P<root>{'|'.join(_KNOWN_ROOTS)})(?P<year>\d{{1,2}})(?P<month>[{_MONTH_CODES}])$"
)


class FuturesContractParser(ContractParser):
    """Parse CME / CBOT futures symbols into ContractMetadata."""

    def can_handle(self, contract_id: str) -> bool:
        return _CONTRACT_PATTERN.match(contract_id) is not None

    def parse(self, contract_id: str) -> ContractMetadata | None:
        match = _CONTRACT_PATTERN.match(contract_id)
        if match is None:
            return None
        return ContractMetadata(
            domain="futures",
            contract_type="futures_outright",
            raw_id=contract_id,
            extra={
                "root": match.group("root"),
                "year_digits": match.group("year"),
                "month_code": match.group("month"),
            },
        )

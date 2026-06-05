"""Contract-ID parser for CME/CBOT futures.

Matches the symbol shape ``TSMOMStrategy._build_signal`` and
``EquityIndexBetaHedge._build_signal`` emit, which is
``{ROOT}{CONTRACT_MONTH}`` where ``contract_month`` is built by
``FuturesContractRegistry.resolve()`` as ``{month_code}{year:02d}``
(``futures_registry.py``). So the canonical symbol is **month-code first,
then a two-digit year** — e.g. ``MESM26`` (MES, M=June, 2026),
``ESZ25`` (ES, Z=December, 2025), ``CLN26`` (CL, N=July, 2026).

    Earlier revisions of this parser used a *year-first* regex
    (``{ROOT}{year}{month_code}``), which never matched a single real
    emitted symbol. It was harmless only because futures route via an
    explicit ``--domain futures`` and never consulted ``can_handle()``.
    The cross-domain foreign-contract guard (``LiveTrader``) DOES consult
    it, so the ordering is now fixed + locked by a round-trip CI test
    (``test_parser_plugin.py``) against the registry's emit sites.

Roots are restricted to the families registered in
``configs/futures_specs.json``. ``can_handle()`` returning ``False`` means
"this parser does not claim the symbol" (unknown root or non-futures
shape) — it is NOT a parse error and callers must not treat it as one.
The list is kept hardcoded (so ``can_handle()`` stays import-light and
synchronous) and pinned to the registry by ``test_parser_plugin.py``,
which fails CI if the two ever diverge.
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# CME month codes: F=Jan, G=Feb, H=Mar, J=Apr, K=May, M=Jun, N=Jul, Q=Aug,
# U=Sep, V=Oct, X=Nov, Z=Dec. Matches MONTH_CODE_TO_MONTH in
# sibyl.markets.futures_registry — keep in sync if CME ever adds codes.
_MONTH_CODES = "FGHJKMNQUVXZ"

# All 35 families in configs/futures_specs.json. Hardcoded so can_handle()
# stays import-light; pinned to FuturesContractRegistry.all_roots() by
# test_parser_plugin.py (fails CI on drift).
_KNOWN_ROOTS: tuple[str, ...] = (
    # equity indices
    "ES",
    "MES",
    "NQ",
    "MNQ",
    "RTY",
    "M2K",
    "YM",
    "MYM",
    # treasuries
    "ZN",
    "ZB",
    "ZF",
    "ZT",
    # volatility
    "VX",
    "VXM",
    # energy
    "CL",
    "NG",
    "HO",
    "RB",
    "BZ",
    # metals
    "GC",
    "SI",
    "HG",
    "PA",
    "PL",
    # grains / oilseeds
    "ZC",
    "ZW",
    "ZS",
    "ZL",
    "ZM",
    # FX
    "6A",
    "6B",
    "6C",
    "6E",
    "6J",
    "6S",
)

# Alternation must try longer roots first so a 2-char root that prefixes a
# 3-char one (VX ⊂ VXM) can't shadow it. Sort by length desc, then alpha.
_ROOTS_BY_SPECIFICITY = sorted(_KNOWN_ROOTS, key=lambda r: (-len(r), r))

# {ROOT}{month_code}{2-digit year} — e.g. MESM26, ESZ25, CLN26.
# Matches FuturesContractRegistry.resolve() contract_month = f"{code}{yy:02d}".
_CONTRACT_PATTERN = re.compile(
    rf"^(?P<root>{'|'.join(_ROOTS_BY_SPECIFICITY)})"
    rf"(?P<month>[{_MONTH_CODES}])(?P<year>\d{{2}})$"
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
                "month_code": match.group("month"),
                "year_digits": match.group("year"),
            },
        )

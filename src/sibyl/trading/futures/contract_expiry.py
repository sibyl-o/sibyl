"""Is a held futures contract month still live? The registry's own rule decides.

A paper futures contract id is ``<ROOT><MONTH CODE><YY>`` (``VXN26``, ``6EZ26``).
Its last trading day comes from :meth:`FuturesContractRegistry.expiry_for`, the
same rule :meth:`~FuturesContractRegistry.front_month` uses, so "expired" here
means exactly what the registry means by "no longer a front-month candidate":
last trading day strictly before ``as_of``. On its last trading day a contract
is still live. There is no second calendar.

An id the registry cannot date (an unknown root, a month outside the family's
cycle, a malformed suffix) is reported as ``None``, never guessed. Each caller
decides what an undatable contract means for it.
"""

from __future__ import annotations

from datetime import date
from typing import Protocol


class ExpiryRegistry(Protocol):
    """The slice of :class:`FuturesContractRegistry` this module reads."""

    def expiry_for(self, root: str, year: int, month_code: str) -> date: ...


def last_trading_day(registry: ExpiryRegistry, contract_id: str) -> date | None:
    """The registry's last trading day for ``contract_id``, or None when it cannot say."""
    year = contract_id[-2:]
    if not (year.isascii() and year.isdigit()):
        return None  # int() alone takes '+6', '-6' and ' 6': VXZ+6 would read as 2006
    try:
        # expiry_for raises KeyError (unknown root) or ValueError (month outside the
        # family's cycle, or not a month code).
        return registry.expiry_for(contract_id[:-3], 2000 + int(year), contract_id[-3])
    except (KeyError, ValueError, IndexError):
        return None


def is_expired(registry: ExpiryRegistry, contract_id: str, as_of: date) -> bool | None:
    """True once ``as_of`` is past the contract's last trading day; None if undatable."""
    ltd = last_trading_day(registry, contract_id)
    if ltd is None:
        return None
    return ltd < as_of

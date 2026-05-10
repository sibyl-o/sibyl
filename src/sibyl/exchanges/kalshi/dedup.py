"""Kalshi event-level deduplication for correlated bets.

Kalshi binary markets list each contest as two contracts (one per outcome):
    KXNHLGAME-26APR16STLUTA-STL  — "Blues win?"
    KXNHLGAME-26APR16STLUTA-UTA  — "Utah wins?"

`NO on STL` and `YES on UTA` are mathematically identical — they always
settle the same way. Taking both positions doubles exposure, doesn't
diversify.

This module provides deduplication utilities that should be applied
between signal generation and order placement.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol


class _HasContractId(Protocol):
    """Duck-typed protocol for any object with contract_id + edge_cents."""

    contract_id: str
    edge_cents: int


@dataclass(frozen=True)
class _Rankable:
    contract_id: str
    edge_cents: int


def event_ticker_of(contract_id: str) -> str:
    """Extract the event ticker from a Kalshi binary market contract.

    Kalshi format: ``SERIES-EVENT-TEAM`` where the last hyphen-separated
    segment identifies the outcome (team, strike level, etc.).

    Examples:
        >>> event_ticker_of("KXNHLGAME-26APR16STLUTA-STL")
        'KXNHLGAME-26APR16STLUTA'
        >>> event_ticker_of("KXNFLGAME-26SEP08KCBAL-KC")
        'KXNFLGAME-26SEP08KCBAL'

    For contracts without the trailing outcome (unusual but possible),
    returns the contract_id unchanged.
    """
    if "-" not in contract_id:
        return contract_id
    event, _, _outcome = contract_id.rpartition("-")
    if not event:
        return contract_id
    return event


def dedupe_by_event(
    signals: list[_HasContractId],
    *,
    keep: str = "highest_edge",
) -> list[_HasContractId]:
    """Remove correlated bets — keep one signal per event ticker.

    Use this between signal generation and order placement to prevent
    the correlated-bet trap (taking both sides of the same contest).

    Args:
        signals: Iterable of signal-like objects (must have ``contract_id``
            and ``edge_cents`` attributes).
        keep: Strategy for picking the winner when multiple signals exist
            per event. Currently supports ``"highest_edge"`` only.

    Returns:
        Deduplicated list preserving input order among survivors.

    Example:
        >>> @dataclass
        ... class Sig:
        ...     contract_id: str
        ...     edge_cents: int
        >>> sigs = [
        ...     Sig("KXNHLGAME-26APR16STLUTA-STL", 18),
        ...     Sig("KXNHLGAME-26APR16STLUTA-UTA", 16),
        ...     Sig("KXNHLGAME-26APR16LACGY-LA", 26),
        ... ]
        >>> result = dedupe_by_event(sigs)
        >>> {s.contract_id for s in result}
        {'KXNHLGAME-26APR16STLUTA-STL', 'KXNHLGAME-26APR16LACGY-LA'}
    """
    if keep != "highest_edge":
        raise ValueError(f"keep='{keep}' not supported (use 'highest_edge')")

    # Pick highest-edge signal per event
    best_per_event: dict[str, _HasContractId] = {}
    for sig in signals:
        event = event_ticker_of(sig.contract_id)
        existing = best_per_event.get(event)
        if existing is None or sig.edge_cents > existing.edge_cents:
            best_per_event[event] = sig

    # Preserve original order
    winners = set(id(s) for s in best_per_event.values())
    return [s for s in signals if id(s) in winners]


# Patterns whose contract_id ALONE encodes the full event (date + matchup),
# making string-level event_ticker_of() safe for deduplication. Other binary
# game series (KXMLB-{YY}-WIN-{TEAM}, KXNFL-{YY}-WIN-{TEAM}) drop the date
# from the contract_id and would over-dedup across the season — those rely
# on scanner-level dedup via the domain's contract_generator, which has
# access to Kalshi's event_ticker field.
_UNAMBIGUOUS_BINARY_GAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^KXNHLGAME-", re.IGNORECASE),
    re.compile(r"^KXNBAGAME-", re.IGNORECASE),
    re.compile(r"^KXNCAABGAME-", re.IGNORECASE),
    re.compile(r"^KXNCAAFBGAME-", re.IGNORECASE),
)


def dedupe_contract_ids_by_event(contract_ids: list[str]) -> list[str]:
    """Defense-in-depth: dedup binary-game contract IDs whose event is
    unambiguously encoded in the contract_id itself.

    Order-preserving. For each duplicate group the alphabetically-first
    ticker is kept so the choice is deterministic across runs. Contracts
    not matching the unambiguous-binary-game pattern (crypto strikes,
    weather highs, economics, MLB/NFL game contracts whose IDs lack a
    date, futures, etc.) are passed through unchanged.

    Use this as a belt-and-suspenders pass after assembling contract_ids
    from multiple sources (scanner, manual TOML config, CLI args). The
    primary scanner-level dedup happens in each domain's contract_generator
    via :func:`sibyl.domains.shared.binary_event_dedup.dedupe_binary_pairs`,
    which has parsed metadata + Kalshi event_ticker available.
    """

    def _eligible(cid: str) -> bool:
        return any(p.match(cid) for p in _UNAMBIGUOUS_BINARY_GAME_PATTERNS)

    canonical: dict[str, str] = {}
    for cid in contract_ids:
        if not _eligible(cid):
            continue
        event = event_ticker_of(cid)
        existing = canonical.get(event)
        if existing is None or cid < existing:
            canonical[event] = cid

    winners = set(canonical.values())
    out: list[str] = []
    for cid in contract_ids:
        if not _eligible(cid):
            out.append(cid)
        elif cid in winners:
            out.append(cid)
    return out


def is_correlated_pair(contract_a: str, contract_b: str) -> bool:
    """Check if two Kalshi contracts are on the same binary event.

    Returns True if both contracts share the same event ticker (binary
    market from opposite sides), False otherwise.

    Examples:
        >>> is_correlated_pair(
        ...     "KXNHLGAME-26APR16STLUTA-STL",
        ...     "KXNHLGAME-26APR16STLUTA-UTA",
        ... )
        True
        >>> is_correlated_pair(
        ...     "KXNHLGAME-26APR16STLUTA-STL",
        ...     "KXNHLGAME-26APR16LACGY-LA",
        ... )
        False
    """
    return contract_a != contract_b and event_ticker_of(contract_a) == event_ticker_of(contract_b)

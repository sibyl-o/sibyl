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
from dataclasses import dataclass, field
from typing import Any, NewType, Protocol

# A binary event's identity — the SERIES-EVENT prefix shared by both outcome
# contracts (e.g. "KXNHLGAME-26APR16STLUTA"). A distinct NewType so mypy flags
# any site that passes a raw contract_id (which still carries the -TEAM suffix)
# where an event key is required; construct it only via event_id_of().
EventId = NewType("EventId", str)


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


def is_unambiguous_binary_game(contract_id: str) -> bool:
    """True when ``contract_id`` alone names one binary game (date + matchup), i.e. it
    matches a ``_UNAMBIGUOUS_BINARY_GAME_PATTERNS`` series. Such a contract is never a
    scalar-bracket leg: its event's other contract is ``NO`` on it."""
    return any(p.match(contract_id) for p in _UNAMBIGUOUS_BINARY_GAME_PATTERNS)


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

    _eligible = is_unambiguous_binary_game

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


# ── Structural prevention of the correlated-bet trap ──────────────────────────
#
# dedupe_by_event() above is a *filter you must remember to call* — scanners
# emit both sides raw, and the rule file documents that direct callers bypass
# it. The types below make a double-sided bet on one binary event
# UNREPRESENTABLE instead: a BinaryPortfolio is keyed on EventId, so a second
# bet on the same event collides on the key and cannot coexist with the first.
# Python can't make this a compile error (NewType is erased), but the structure
# is enforced at runtime + mypy flags raw-str-where-EventId-expected.


def event_id_of(contract_id: str) -> EventId:
    """Typed event key for a Kalshi binary contract (the SERIES-EVENT prefix)."""
    return EventId(event_ticker_of(contract_id))


class CorrelatedBetError(ValueError):
    """Raised when a second bet on an event already held in a BinaryPortfolio
    is added under the ``"reject"`` conflict policy (the doubling trap)."""


@dataclass(frozen=True)
class EventBet:
    """A single chosen outcome for one binary event.

    Carries the originating signal so callers can recover it. Built only via
    BinaryPortfolio, so its ``event`` is always the stripped EventId.
    """

    event: EventId
    contract_id: str
    edge_cents: int
    signal: Any = None


class BinaryPortfolio:
    """At most one bet per binary event — enforced by construction.

    The both-sides trap (``NO on A`` == ``YES on B``) is unrepresentable: the
    backing map is keyed on EventId, so a second bet on the same event either
    replaces the first (keep-higher-edge) or is rejected — it can never sit
    alongside it. This is the structural replacement for *remembering* to call
    dedupe_by_event(); ``orders()``/``signals()`` are the only ways out to the
    exchange.
    """

    def __init__(self) -> None:
        self._by_event: dict[EventId, EventBet] = {}

    @classmethod
    def from_signals(
        cls,
        signals: list[_HasContractId],
        *,
        keep: str = "highest_edge",
    ) -> BinaryPortfolio:
        """Build a portfolio from raw signals, deduping correlated bets.

        Equivalent to dedupe_by_event() but returns the structural type rather
        than a list, so the ≤1-per-event invariant travels downstream.
        """
        if keep != "highest_edge":
            raise ValueError(f"keep='{keep}' not supported (use 'highest_edge')")
        portfolio = cls()
        for sig in signals:
            portfolio.add(
                EventBet(
                    event=event_id_of(sig.contract_id),
                    contract_id=sig.contract_id,
                    edge_cents=sig.edge_cents,
                    signal=sig,
                ),
                on_conflict="keep_higher_edge",
            )
        return portfolio

    def add(self, bet: EventBet, *, on_conflict: str = "keep_higher_edge") -> None:
        """Add a bet. On a same-event collision, keep the higher edge (default)
        or raise CorrelatedBetError (``on_conflict="reject"``)."""
        existing = self._by_event.get(bet.event)
        if existing is None:
            self._by_event[bet.event] = bet
            return
        if on_conflict == "reject":
            raise CorrelatedBetError(
                f"double-sided bet on event {bet.event!r}: "
                f"already hold {existing.contract_id}, refused {bet.contract_id}"
            )
        if on_conflict == "keep_higher_edge":
            if bet.edge_cents > existing.edge_cents:
                self._by_event[bet.event] = bet
            return
        raise ValueError(f"on_conflict={on_conflict!r} not supported")

    def bets(self) -> list[EventBet]:
        return list(self._by_event.values())

    def signals(self) -> list[Any]:
        """The surviving originating signals — at most one per event."""
        return [b.signal for b in self._by_event.values() if b.signal is not None]

    def contract_ids(self) -> list[str]:
        return [b.contract_id for b in self._by_event.values()]

    def __len__(self) -> int:
        return len(self._by_event)

    def __contains__(self, event: object) -> bool:
        return event in self._by_event


@dataclass
class BracketExposure:
    """A scalar-bracket event (crypto / some weather) — a DIFFERENT case.

    A scalar-bracket event is an exhaustive, mutually-exclusive partition (one
    ``less`` tail + many ``between`` brackets + one ``greater`` tail); EXACTLY
    one settles YES. Holding several legs is therefore LEGAL — they are
    different outcomes, not the same bet — so this is NOT the binary doubling
    trap and must not be forced to ≤1 leg. But the legs are negatively
    correlated (a partition), so they form ONE exposure unit: position limits
    see them as one, and Kelly sizing must be joint, not per-leg i.i.d.

    A distinct type from BinaryPortfolio so the wrong rule can't be applied to
    the wrong market: you cannot accidentally ≤1-dedupe a bracket, nor treat a
    binary event's two sides as an independent partition.
    """

    event: EventId
    legs: dict[str, EventBet] = field(default_factory=dict)

    def add_leg(self, bet: EventBet) -> None:
        """Add a bracket leg. All legs must belong to this exposure's event."""
        if bet.event != self.event:
            raise ValueError(
                f"leg {bet.contract_id} (event {bet.event!r}) does not belong to "
                f"bracket exposure for event {self.event!r}"
            )
        self.legs[bet.contract_id] = bet

    def total_edge_cents(self) -> int:
        """Summed edge across legs — for the ONE joint exposure unit."""
        return sum(b.edge_cents for b in self.legs.values())

    def __len__(self) -> int:
        return len(self.legs)

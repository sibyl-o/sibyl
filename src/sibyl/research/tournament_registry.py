"""Domain → Tournament instance lookup.

Centralizes per-domain Tournament configuration so the materializer
(``scripts/hypothesis_to_tournament.py``) and the rank cron
(``scripts/tournament_rank.py``) don't both have to know which domains
exist and how to construct each one.

Stage 3b registers ``equities`` and ``crypto``. Stage 3c+ adds the
remaining sports / weather / economics domains as their per-domain
scorers ship.

Lazy-init: instances are created the first time ``get_tournament``
is called for a given domain. Tests can swap behavior with
:func:`set_tournament` (override) or :func:`reset_registry`.
"""

from __future__ import annotations

import logging

from sibyl.research.tournament import (
    CryptoTournament,
    EquityTournament,
    Tournament,
)

logger = logging.getLogger(__name__)


# Domains we know how to instantiate. Order matters only for the
# documented "supported" output below; runtime behavior is set-based.
SUPPORTED_DOMAINS: frozenset[str] = frozenset({"equities", "crypto"})

_FACTORIES: dict[str, type[Tournament]] = {
    "equities": EquityTournament,
    "crypto": CryptoTournament,
}

# Per-domain singleton cache. Lazy-init avoids loading state files for
# domains the caller never asks about.
_INSTANCES: dict[str, Tournament] = {}


def get_tournament(domain: str) -> Tournament:
    """Return the configured Tournament instance for ``domain``.

    Raises ``KeyError`` for unknown domains. Callers that want a
    soft-skip path should use :func:`get_tournament_or_none` instead.
    """
    if domain not in _FACTORIES:
        raise KeyError(
            f"no Tournament registered for domain {domain!r} "
            f"(supported: {sorted(SUPPORTED_DOMAINS)})"
        )
    if domain not in _INSTANCES:
        _INSTANCES[domain] = _FACTORIES[domain]()
        logger.debug("instantiated %s tournament", domain)
    return _INSTANCES[domain]


def get_tournament_or_none(domain: str) -> Tournament | None:
    """Soft variant — returns None for unknown domains."""
    if domain not in _FACTORIES:
        return None
    return get_tournament(domain)


def is_supported(domain: str) -> bool:
    """True iff ``domain`` has a registered Tournament class."""
    return domain in _FACTORIES


def supported_domains() -> frozenset[str]:
    """Read-only view of the supported domain set."""
    return SUPPORTED_DOMAINS


# ── Test / integration overrides ─────────────────────────────────────


def set_tournament(domain: str, tournament: Tournament) -> None:
    """Override the cached instance for ``domain`` (test seam).

    Lets tests inject a Tournament built against a temp state path so
    they don't need to mock the JSON-persistence layer.
    """
    _INSTANCES[domain] = tournament


def reset_registry() -> None:
    """Drop all cached instances (test-only). Factories stay registered."""
    _INSTANCES.clear()

"""Domain → Tournament instance + scorer lookup.

Centralizes per-domain Tournament configuration so the materializer
(``scripts/hypothesis_to_tournament.py``), the round runner
(``scripts/tournament_round.py``), and the rank cron
(``scripts/tournament_rank.py``) don't have to know which domains
exist and how to construct each one.

Stage 3b registers ``equities`` and ``crypto``. Stage 3c+ adds the
remaining sports / weather / economics domains as their per-domain
scorers ship.

Two lookups: :func:`get_tournament` (instance) and :func:`get_scorer`
(callable that consumes a TOURNAMENT_RUN payload + as_of timestamp and
returns a ``RoundResult``).

Lazy-init: instances are created the first time ``get_tournament``
is called for a given domain. Tests can swap behavior with
:func:`set_tournament` (override) or :func:`reset_registry`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sibyl.research.tournament import (
    CryptoTournament,
    EquityTournament,
    RoundResult,
    Tournament,
    score_round_for_challenger,
    score_round_for_crypto_challenger,
)

logger = logging.getLogger(__name__)


# Domains we know how to instantiate. Order matters only for the
# documented "supported" output below; runtime behavior is set-based.
SUPPORTED_DOMAINS: frozenset[str] = frozenset({"equities", "crypto"})

_FACTORIES: dict[str, type[Tournament]] = {
    "equities": EquityTournament,
    "crypto": CryptoTournament,
}


# Per-domain scorer adapter. Each adapter takes the TOURNAMENT_RUN
# ticket's payload + an as_of ISO timestamp and returns a RoundResult.
# Adapters are pure-callable so tests can substitute them without
# touching the registry instances.
ScorerAdapter = Callable[[dict[str, Any], str], RoundResult]


def _equities_scorer(payload: dict[str, Any], as_of: str) -> RoundResult:
    """Equities adapter: walk-forward IC via score_round_for_challenger."""
    challenger_name = str(payload.get("challenger_name") or "")
    parent = str(payload.get("parent_model_id") or "equities_v7")
    model_dir = str(payload.get("model_dir") or f"models/{parent}")
    horizon_days = int(payload.get("horizon_days") or 252)
    return score_round_for_challenger(
        challenger_name=challenger_name,
        model_dir=model_dir,
        as_of=as_of,
        horizon_days=horizon_days,
        cohort_label=str(payload.get("cohort_label") or ""),
    )


def _crypto_scorer(payload: dict[str, Any], as_of: str) -> RoundResult:
    """Crypto adapter: validator-outcomes Brier-skill."""
    challenger_name = str(payload.get("challenger_name") or "")
    window_days = int(payload.get("window_days") or 30)
    outcomes_path = str(payload.get("outcomes_path") or "data/validator_outcomes.jsonl")
    return score_round_for_crypto_challenger(
        challenger_name=challenger_name,
        as_of=as_of,
        window_days=window_days,
        outcomes_path=outcomes_path,
        cohort_label=str(payload.get("cohort_label") or ""),
    )


# Default scorers preserved separately so reset_registry() can restore
# them after a test mutates the live mapping via set_scorer.
_DEFAULT_SCORERS: dict[str, ScorerAdapter] = {
    "equities": _equities_scorer,
    "crypto": _crypto_scorer,
}

_SCORERS: dict[str, ScorerAdapter] = dict(_DEFAULT_SCORERS)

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


def get_scorer(domain: str) -> ScorerAdapter:
    """Return the scorer adapter for ``domain``. Raises KeyError on unknown."""
    if domain not in _SCORERS:
        raise KeyError(
            f"no scorer registered for domain {domain!r} (supported: {sorted(SUPPORTED_DOMAINS)})"
        )
    return _SCORERS[domain]


def get_scorer_or_none(domain: str) -> ScorerAdapter | None:
    """Soft variant — None for unknown domains."""
    return _SCORERS.get(domain)


def set_scorer(domain: str, scorer: ScorerAdapter) -> None:
    """Override the scorer for ``domain`` (test seam).

    Lets tests inject a fake scorer without monkeypatching imports.
    Pair with :func:`reset_registry` to clear all overrides.
    """
    _SCORERS[domain] = scorer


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
    """Drop all cached instances + restore default scorers (test-only).

    Factories stay registered. Tests can then re-inject specific
    instances or scorers via :func:`set_tournament` / :func:`set_scorer`.
    """
    _INSTANCES.clear()
    _SCORERS.clear()
    _SCORERS.update(_DEFAULT_SCORERS)

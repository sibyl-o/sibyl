"""Domain → Tournament instance + scorer lookup.

Centralizes per-domain Tournament configuration so the materializer
(``scripts/hypothesis_to_tournament.py``), the round runner
(``scripts/tournament_round.py``), and the rank cron
(``scripts/tournament_rank.py``) don't have to know which domains
exist and how to construct each one.

Stage 3b registered equities + crypto. Stage 3d adds NFL, MLB, NHL,
weather, and economics — all binary-outcome domains share the same
generic Brier-skill scorer (``score_round_for_binary_challenger``)
parameterized by the validator_outcomes.jsonl ``domain`` filter.

Two lookups: :func:`get_tournament` (instance) and :func:`get_scorer`
(callable that consumes a TOURNAMENT_RUN payload + as_of timestamp and
returns a ``RoundResult``).

Lazy-init: instances are created the first time ``get_tournament``
is called for a given domain. Tests can swap behavior with
:func:`set_tournament` / :func:`set_scorer` and reset via
:func:`reset_registry`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from sibyl.research.tournament import (
    CryptoTournament,
    EconomicsTournament,
    EquityTournament,
    MLBTournament,
    NFLTournament,
    NHLTournament,
    RoundResult,
    Tournament,
    WeatherTournament,
    score_round_for_binary_challenger,
    score_round_for_challenger,
)

logger = logging.getLogger(__name__)


# Domains we know how to instantiate. Stage 3d expanded to all 7.
SUPPORTED_DOMAINS: frozenset[str] = frozenset(
    {"equities", "crypto", "nfl", "mlb", "nhl", "weather", "economics"}
)

_FACTORIES: dict[str, type[Tournament]] = {
    "equities": EquityTournament,
    "crypto": CryptoTournament,
    "nfl": NFLTournament,
    "mlb": MLBTournament,
    "nhl": NHLTournament,
    "weather": WeatherTournament,
    "economics": EconomicsTournament,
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


def _make_binary_scorer(domain: str) -> ScorerAdapter:
    """Factory for the 6 binary-outcome domains. Returns a named adapter
    that calls the generic Brier-skill scorer with a fixed domain filter.

    Named (rather than lambda) so log lines surface the domain in
    tracebacks and the registry's introspection is readable.
    """

    def _adapter(payload: dict[str, Any], as_of: str) -> RoundResult:
        challenger_name = str(payload.get("challenger_name") or "")
        window_days = int(payload.get("window_days") or 30)
        outcomes_path = str(payload.get("outcomes_path") or "data/validator_outcomes.jsonl")
        # Per-challenger filter: when the TOURNAMENT_RUN payload sets
        # ``model_id_filter`` (typically = challenger_name), the scorer
        # only counts outcomes whose model_id matches. Omit (None) to
        # preserve the legacy "all challengers see same outcomes" path.
        raw_filter = payload.get("model_id_filter")
        model_id_filter = str(raw_filter) if raw_filter else None
        return score_round_for_binary_challenger(
            challenger_name=challenger_name,
            as_of=as_of,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
            cohort_label=str(payload.get("cohort_label") or ""),
            model_id_filter=model_id_filter,
        )

    _adapter.__name__ = f"_{domain}_scorer"
    _adapter.__doc__ = f"{domain.capitalize()} adapter: validator-outcomes Brier-skill."
    return _adapter


# Default scorers preserved separately so reset_registry() can restore
# them after a test mutates the live mapping via set_scorer.
_DEFAULT_SCORERS: dict[str, ScorerAdapter] = {
    "equities": _equities_scorer,
    "crypto": _make_binary_scorer("crypto"),
    "nfl": _make_binary_scorer("nfl"),
    "mlb": _make_binary_scorer("mlb"),
    "nhl": _make_binary_scorer("nhl"),
    "weather": _make_binary_scorer("weather"),
    "economics": _make_binary_scorer("economics"),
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

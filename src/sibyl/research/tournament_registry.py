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

from sibyl.domains.equities.challenger_trainer import train_challenger_model
from sibyl.research.strategy_tournament import (
    CommodityTournament,
    FuturesTournament,
    score_round_for_strategy_pnl,
)
from sibyl.research.tournament import (
    ChallengerSpec,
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
    {
        "equities",
        "crypto",
        "nfl",
        "mlb",
        "nhl",
        "weather",
        "economics",
        # WS-FLY: continuous-PnL strategy sleeves (scored on PSR/DSR, not IC/Brier).
        "futures",
        "commodity",
    }
)

_FACTORIES: dict[str, type[Tournament]] = {
    "equities": EquityTournament,
    "crypto": CryptoTournament,
    "nfl": NFLTournament,
    "mlb": MLBTournament,
    "nhl": NHLTournament,
    "weather": WeatherTournament,
    "economics": EconomicsTournament,
    "futures": FuturesTournament,
    "commodity": CommodityTournament,
}


# Per-domain scorer adapter. Each adapter takes the TOURNAMENT_RUN
# ticket's payload + an as_of ISO timestamp and returns a RoundResult.
# Adapters are pure-callable so tests can substitute them without
# touching the registry instances.
ScorerAdapter = Callable[[dict[str, Any], str], RoundResult]


def _equities_scorer(payload: dict[str, Any], as_of: str) -> RoundResult:
    """Equities adapter: walk-forward IC via score_round_for_challenger.

    The round runs with ``as_of=now``, but the realized horizon return is
    ``price[as_of + horizon_days] / price[as_of] - 1`` — so the scoring date must
    sit at least ``horizon_days`` in the PAST, else every ticker has no forward
    price and is skipped (``n_obs=0``, ``ic=None``). Anchor the scoring date
    ``horizon_days`` back (+7d buffer for the latest-close lookup / weekends).
    A caller may pin ``payload["score_as_of"]`` to replay a specific fold.
    """
    import pandas as pd

    challenger_name = str(payload.get("challenger_name") or "")
    parent = str(payload.get("parent_model_id") or "equities_v7")
    model_dir = str(payload.get("model_dir") or f"models/{parent}")
    horizon_days = int(payload.get("horizon_days") or 252)
    pinned = payload.get("score_as_of")
    if pinned:
        score_as_of = str(pinned)
    else:
        score_as_of = (pd.Timestamp(as_of) - pd.Timedelta(days=horizon_days + 7)).date().isoformat()
    # Per-challenger feature ablation (flywheel audit #3): the registered
    # ChallengerSpec.feature_subset restricts which model features the scorer
    # may use, so subset-bearing challengers score differently instead of
    # every challenger reading the identical full-feature equities_v7 model.
    raw_subset = payload.get("feature_subset")
    feature_subset = [str(f) for f in raw_subset] if isinstance(raw_subset, list) else None
    # Slice 2/3 — train-on-demand for feature_additions challengers. Score-time
    # ablation (feature_subset) can only RESTRICT the parent's features; it cannot
    # ADD new ones, so an additions challenger would otherwise score the
    # byte-identical parent and never win on merit. Train a cheap variant once
    # into models/<challenger>/ (cached), point model_dir at it, and clear the
    # subset (the variant already carries the right feature set). Fail-soft: any
    # training error, or an addition the extractor can't materialize (slice-3
    # guard), scores the parent baseline + logs — it never crashes the round.
    raw_add = payload.get("feature_additions")
    feature_additions = [str(f) for f in raw_add if str(f)] if isinstance(raw_add, list) else []
    # Approach C-A: pointwise {name, formula} features. Trained into the variant
    # (challenger_trainer adds the formula name to the allowlist + computes it via
    # build_feature_row) and scored with the SAME formulas (ValueScorer computes
    # them) → train==score. Names join the materializability check below.
    raw_formulas = payload.get("formula_features")
    formula_features = (
        [f for f in raw_formulas if isinstance(f, dict) and f.get("name") and f.get("formula")]
        if isinstance(raw_formulas, list)
        else []
    )
    formula_names = [str(f["name"]) for f in formula_features]
    fallback_note = ""
    score_formulas: list[dict[str, str]] | None = None
    scored_variant = False  # True once a DISTINCT trained variant is what we score
    # Leakage embargo (ADR-021 truth-instrument): the variant is scored OUT-OF-SAMPLE at
    # score_as_of over a horizon_days-forward return, so it must NOT train on any row
    # whose label window overlaps [score_as_of, score_as_of+horizon). Cut training at
    # score_as_of - horizon so the newest kept label realizes exactly at score_as_of.
    # Without this the variant is retrained THROUGH its own scoring window and beats the
    # FROZEN parent by construction (in-sample), independent of feature quality.
    train_data_end = (
        (pd.Timestamp(score_as_of) - pd.Timedelta(days=horizon_days)).date().isoformat()
    )
    if feature_additions or formula_features:
        import json
        import shutil
        from pathlib import Path

        variant_dir = Path("models") / challenger_name
        cutoff_marker = variant_dir / "train_cutoff.txt"
        # The cache is valid ONLY if the variant was trained at THIS cutoff. A missing
        # marker = a pre-embargo (leaked) cache; a different cutoff = a different fold —
        # either way retrain, never silently reuse a variant trained on the wrong window.
        cache_valid = (
            (variant_dir / "feature_names.json").exists()
            and cutoff_marker.exists()
            and cutoff_marker.read_text().strip() == train_data_end
        )
        try:
            if not cache_valid:
                # Train into a sibling staging dir, then atomically promote on success. A
                # mid-train crash must not leave a half-written models/<challenger>/ whose
                # feature_names.json exists (the check would trust it forever). Promote
                # only a fully-trained dir so the cache is all-or-nothing.
                staging = variant_dir.with_name(variant_dir.name + ".training")
                if staging.exists():
                    shutil.rmtree(staging)
                train_challenger_model(
                    spec=ChallengerSpec(
                        name=challenger_name,
                        parent_model_id=parent,
                        feature_additions=feature_additions,
                        formula_features=formula_features,
                    ),
                    parent_model_dir=model_dir,
                    output_dir=str(staging),
                    data_end_date=train_data_end,
                )
                (staging / "train_cutoff.txt").write_text(train_data_end)
                if variant_dir.exists():
                    shutil.rmtree(variant_dir)
                staging.rename(variant_dir)
            variant_features = set(json.loads((variant_dir / "feature_names.json").read_text()))
            materialized = [f for f in (feature_additions + formula_names) if f in variant_features]
            if materialized:
                model_dir = str(variant_dir)  # score the trained variant
                feature_subset = None
                scored_variant = True  # a genuinely distinct model
                # Compute the SAME formulas at score time (train==score invariant).
                score_formulas = formula_features or None
            else:
                fallback_note = "additions/formulas not materializable — scored as parent baseline"
                logger.warning(
                    "challenger %s: none of additions %s / formulas %s are materializable "
                    "— scoring as parent baseline",
                    challenger_name,
                    feature_additions,
                    formula_names,
                )
        except Exception:  # noqa: BLE001 — train-on-demand must never crash the round
            fallback_note = "train-on-demand failed — scored as parent baseline"
            logger.warning(
                "train-on-demand failed for %s; scoring as parent baseline",
                challenger_name,
                exc_info=True,
            )
    # E2 clone-guard (ADR-021 flywheel closure): a challenger that CLAIMED
    # feature_additions/formulas but materialized NONE, and carries no feature_subset
    # to distinguish it, is BYTE-IDENTICAL to the parent. Scoring it would attribute
    # the PARENT's IC to a "challenger" that is not a distinct model — the exact
    # degeneracy that made every equities challenger score the identical parent IC
    # (ic=-0.1369) so the tournament could never pick a winner. REFUSE: return a
    # KILLED round (ic=None, n_obs=0) so a clone never pollutes the leaderboard. A
    # challenger with only a feature_subset (no additions) IS distinct and is scored.
    claimed_features = bool(feature_additions or formula_features)
    if claimed_features and not scored_variant and not feature_subset:
        logger.warning(
            "challenger %s: KILLED as NON-DISTINCT CLONE (%s) — refusing to score the "
            "parent baseline as a challenger (E2 clone-guard)",
            challenger_name,
            fallback_note or "additions/formulas did not materialize",
        )
        return RoundResult(
            challenger_name=challenger_name,
            round_at=as_of,
            ic=None,
            n_observations=0,
            n_tickers=0,
            cohort_label=str(payload.get("cohort_label") or ""),
            notes=(
                "non_distinct_clone (E2 clone-guard): "
                f"{fallback_note or 'additions/formulas did not materialize'}"
            ),
        )
    result = score_round_for_challenger(
        challenger_name=challenger_name,
        model_dir=model_dir,
        as_of=score_as_of,
        horizon_days=horizon_days,
        cohort_label=str(payload.get("cohort_label") or ""),
        feature_subset=feature_subset,
        formula_features=score_formulas,
    )
    # Stamp the fallback into the round so the leaderboard can distinguish a
    # challenger that genuinely scored a trained variant from one that silently
    # fell back to the parent baseline (a persistently-failing additions
    # challenger would otherwise accrue parent-IC rounds indistinguishable from a
    # legitimately uncompetitive one — visible only in logs).
    if fallback_note:
        result.notes = (
            f"{result.notes}; {fallback_note}".lstrip("; ") if result.notes else fallback_note
        )
    return result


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
        # Per-challenger inference filter (plan item #2). Baselines from
        # seed_tournament_challengers.py leave this absent → all-outcomes
        # scoring. v17-cohort seeds set it to scope rows to each model.
        model_id_filter = payload.get("model_id_filter")
        return score_round_for_binary_challenger(
            challenger_name=challenger_name,
            as_of=as_of,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
            cohort_label=str(payload.get("cohort_label") or ""),
            model_id_filter=str(model_id_filter) if model_id_filter else None,
        )

    _adapter.__name__ = f"_{domain}_scorer"
    _adapter.__doc__ = f"{domain.capitalize()} adapter: validator-outcomes Brier-skill."
    return _adapter


def _weather_venue_scorer(payload: dict[str, Any], as_of: str) -> RoundResult:
    """Weather adapter: Brier-skill against the VENUE's verdict, not our settler's.

    ``outcomes_path`` is deliberately ignored: ``validator_outcomes.jsonl`` carries our
    own settler's labels, 797 of 1,752 of whose weather rows disagree with Kalshi
    (2026-09-24). See :mod:`sibyl.research.weather_fitness`.

    THREE KINDS OF ENTRY. The baseline is identified by the tournament's own predicate
    (``role``, else the ``_baseline`` suffix), not a second copy of it. It is scored on
    the incumbent's record-only cohort.

    A challenger with a registered predictor (RSI PR-4) is scored as that transform
    of the same cohort (:func:`~sibyl.research.weather_fitness.
    score_round_for_weather_challenger`). The predictor, its digest and its
    registration time come from the payload, which the round script builds from the
    REGISTERED spec: ``score_active_challengers`` uses ``spec_record(spec)``, and the ticket
    path lifts these three from the spec unconditionally.

    Any other entry, a roster written before PR-4, returns ``ic=None`` and reads
    nothing. Scoring it would hand it the incumbent's own number under its name: a
    measurement of a model that never ran, which the gates would then judge as a tie,
    a ``mean_ic_below_bar`` FAIL.
    """
    from sibyl.research.tournament import RoundResult, Tournament
    from sibyl.research.weather_fitness import (
        score_round_for_weather_challenger,
        score_round_for_weather_venue,
    )

    name = str(payload.get("challenger_name") or "")
    cohort_label = str(payload.get("cohort_label") or "")
    window_days = int(payload.get("window_days") or 30)
    if Tournament._is_baseline(name, payload):
        return score_round_for_weather_venue(
            challenger_name=name, as_of=as_of, window_days=window_days, cohort_label=cohort_label
        )
    if payload.get("predictor") is not None:
        return score_round_for_weather_challenger(
            challenger_name=name,
            predictor=payload["predictor"],
            predictor_digest=payload.get("predictor_digest"),
            registered_at=payload.get("registered_at"),
            as_of=as_of,
            window_days=window_days,
            cohort_label=cohort_label,
        )
    return RoundResult(
        challenger_name=name,
        round_at=as_of,
        ic=None,
        n_observations=0,
        n_tickers=0,
        cohort_label=cohort_label,
        notes=(
            "not scored: this weather challenger has no predictor, so it cannot run; the "
            "only predictions available are the incumbent's (register an executable "
            "challenger with weather_predictor.register_weather_challenger)"
        ),
    )


def _make_pnl_scorer(domain: str) -> ScorerAdapter:
    """Factory for continuous-PnL domains (futures/commodity).

    Scores a daily-return stream on PSR (deflated Sharpe), NOT prediction IC.
    ``returns`` (in-proc list) or ``returns_path`` (json/jsonl file) +
    ``n_trials`` (active-challenger count) come from the TOURNAMENT_RUN payload.
    """

    def _adapter(payload: dict[str, Any], as_of: str) -> RoundResult:
        return score_round_for_strategy_pnl(
            challenger_name=str(payload.get("challenger_name") or ""),
            as_of=as_of,
            domain=domain,
            returns=payload.get("returns"),
            returns_path=(str(payload["returns_path"]) if payload.get("returns_path") else None),
            n_trials=int(payload.get("n_trials") or 1),
            cohort_label=str(payload.get("cohort_label") or ""),
        )

    _adapter.__name__ = f"_{domain}_pnl_scorer"
    _adapter.__doc__ = f"{domain.capitalize()} adapter: daily-PnL PSR (deflated Sharpe)."
    return _adapter


# Default scorers preserved separately so reset_registry() can restore
# them after a test mutates the live mapping via set_scorer.
_DEFAULT_SCORERS: dict[str, ScorerAdapter] = {
    "equities": _equities_scorer,
    "crypto": _make_binary_scorer("crypto"),
    "nfl": _make_binary_scorer("nfl"),
    "mlb": _make_binary_scorer("mlb"),
    "nhl": _make_binary_scorer("nhl"),
    "weather": _weather_venue_scorer,
    "economics": _make_binary_scorer("economics"),
    "futures": _make_pnl_scorer("futures"),
    "commodity": _make_pnl_scorer("commodity"),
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

"""Shared ADR-005 §5 deploy-gate preconditions.

ADR-005 §5 defers **both** the OCaml deep-hedger NN and the PPO RL execution
agent behind the same two preconditions:

1. **≥5 diverse DL experts** trained and serving calibrated probabilities in a
   production prediction stack (the DirichletStacker re-enable trigger, tracked
   by ``sibyl.domains.crypto.stacker_gate``).
2. **≥100 settlement-conditioned scoring ticks** across ≥3 of the 7 domains.

This module holds the shared check so the hedger gate
(``sibyl.trading.hedging.hedger_gate``) and the execution gate
(``sibyl.execution.rl_deploy_gate``) evaluate identical §5 semantics. Each
caller layers its own domain-specific third precondition on top (NN CVaR vs
analytical for the hedger; corpus readiness / shortfall vs baseline for
execution).

Fail-closed: any missing signal holds the gate.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MIN_DL_EXPERTS = 5
DEFAULT_MIN_SETTLEMENT_TICKS = 100
DEFAULT_MIN_DOMAINS = 3

# v1.2 — DIVERSITY precondition: the dl_expert cohort must be DECORRELATED, not
# just numerous. ADR-005 §5 says "≥5 *diverse* experts" but only the count was
# coded — five copies of one model passed. Require mean pairwise Spearman of the
# experts' predicted probabilities below this bar. Empirically the live v17 cohort
# is 0.987 (near-identical), so it correctly FAILS until genuinely decorrelated.
DIVERSITY_MAX_PAIRWISE_CORR = float(os.getenv("SIBYL_ADR005_DIVERSITY_MAX_CORR", "0.95"))
# Min overlapping predictions per expert pair for a stable correlation; below this
# the metric is undefined → fail-closed (treated as NOT diverse).
MIN_DIVERSITY_OVERLAP = 30

# (total_ticks, n_domains_with_settlements)
SettlementStatsFn = Callable[[], tuple[int, int]]
DLExpertCountFn = Callable[[], int]
# (is_diverse, mean_pairwise_corr_or_None, n_experts_with_data)
DiversityFn = Callable[[], tuple[bool, float | None, int]]


@dataclass(frozen=True)
class Adr005PreconditionResult:
    """Outcome of the shared §5 precondition check."""

    passed: bool
    reason: str | None  # None when passed; else insufficient_dl_experts |
    #                      insufficient_diversity | insufficient_settlement_signal
    detail: dict[str, Any] = field(default_factory=dict)


def count_dl_experts(registry_path: str | Path = "models/registry.json") -> int:
    """Count registry entries tagged ``dl_expert`` (ADR-005 Verification (f)).

    Reads via :class:`~sibyl.models.registry.ModelRegistry` so it honors
    ``SIBYL_REGISTRY_BACKEND`` (PostgreSQL or JSON). ADR-011 Phase 1 makes PG
    the source of truth, where a direct ``registry.json`` read would miss the
    tags. Fail-closed: returns 0 on any error so the gate holds.
    """
    try:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry(path=registry_path)  # honors SIBYL_REGISTRY_BACKEND
        return sum(1 for e in registry.list_all() if "dl_expert" in (e.tags or []))
    except Exception as exc:  # noqa: BLE001 — fail-closed gate: any error → 0 experts
        logger.warning("adr005 gate: registry read failed: %s", exc)
        return 0


def settlement_stats_from_events(*, window_days: int | None = None) -> tuple[int, int]:
    """Real ``(settlement_ticks, n_domains)`` from ``sibyl_events`` (ADR-005 §5).

    Counts persisted settlement events and the distinct domains they span — the
    "settlement-conditioned scoring signal" the §5 maturity check wants. Replaces
    the historical fail-closed ``(0, 0)`` default so the precondition reflects the
    real flywheel activity instead of always reading "insufficient".

    Fail-closed by construction: any error (no DB, table absent, permission)
    returns ``(0, 0)`` so the gate *holds* rather than opening on a bad read —
    same posture as :func:`count_dl_experts`. ``window_days`` optionally restricts
    to recent activity (``None`` = all-time).
    """
    try:
        from sibyl.db import get_db

        where = "event_type ILIKE %s"
        params: list[Any] = ["%settle%"]
        if window_days is not None:
            where += " AND created_at >= now() - (%s || ' days')::interval"
            params.append(str(window_days))
        with get_db().get_connection() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT count(*), count(DISTINCT domain) FROM sibyl_events WHERE {where}",  # noqa: S608 — fixed predicate, params bound
                tuple(params),
            )
            row = cur.fetchone()
        if not row:
            return (0, 0)
        return (int(row[0] or 0), int(row[1] or 0))
    except Exception as exc:  # noqa: BLE001 — fail-closed: any error → (0, 0), gate holds
        logger.warning("adr005 gate: settlement stats read failed: %s", exc)
        return (0, 0)


def dl_expert_model_ids(registry_path: str | Path = "models/registry.json") -> list[str]:
    """The model_ids/names of registry entries tagged ``dl_expert`` (the same set
    :func:`count_dl_experts` counts). Fail-closed: ``[]`` on any error.
    """
    try:
        from sibyl.models.registry import ModelRegistry

        registry = ModelRegistry(path=registry_path)  # honors SIBYL_REGISTRY_BACKEND
        return [
            str(getattr(e, "name", None) or getattr(e, "model_id", ""))
            for e in registry.list_all()
            if "dl_expert" in (e.tags or [])
        ]
    except Exception as exc:  # noqa: BLE001 — fail-closed: any error → no ids → not diverse
        logger.warning("adr005 gate: dl_expert model_ids read failed: %s", exc)
        return []


def cohort_diversity_ok(
    *,
    outcomes_path: str = "data/validator_outcomes.jsonl",
    window_days: int | None = None,
) -> tuple[bool, float | None, int]:
    """Default diversity_fn: are the dl_expert cohort's predictions DECORRELATED?

    Reads the cohort's aligned predicted-probability vectors (the same model_ids
    :func:`count_dl_experts` counts) and requires mean pairwise Spearman below
    :data:`DIVERSITY_MAX_PAIRWISE_CORR`. Requiring overlapping predictions also
    enforces the §5 "serving" half — a dl_expert that emits no predictions can't
    contribute to diversity. Fail-closed: any error, no model_ids, or insufficient
    overlap (mean is ``None``) → NOT diverse, so the gate holds. Lazy import of
    ``cohort_prediction_correlation`` avoids the tournament↔adr005 import cycle.
    """
    try:
        from sibyl.research.tournament import cohort_prediction_correlation

        ids = dl_expert_model_ids()
        result = cohort_prediction_correlation(
            ids,
            outcomes_path=outcomes_path,
            window_days=window_days,
            min_overlap=MIN_DIVERSITY_OVERLAP,
        )
        mean = result.get("mean_pairwise")
        # The honest cohort size is experts that CONTRIBUTED a correlation (≥min_overlap
        # shared predictions), not merely registered — so a 2-of-5 serving sub-cohort
        # can't pass the count the gate layers on top of this.
        n = int(result.get("n_experts_in_pairs") or 0)
        is_diverse = mean is not None and mean < DIVERSITY_MAX_PAIRWISE_CORR
        return (is_diverse, mean, n)
    except Exception as exc:  # noqa: BLE001 — fail-closed: any error → not diverse
        logger.warning("adr005 gate: cohort diversity check failed: %s", exc)
        return (False, None, 0)


def evaluate_adr005_preconditions(
    *,
    dl_expert_count_fn: DLExpertCountFn | None = None,
    settlement_stats_fn: SettlementStatsFn | None = None,
    diversity_fn: DiversityFn | None = None,
    min_dl_experts: int = DEFAULT_MIN_DL_EXPERTS,
    min_settlement_ticks: int = DEFAULT_MIN_SETTLEMENT_TICKS,
    min_domains: int = DEFAULT_MIN_DOMAINS,
) -> Adr005PreconditionResult:
    """Evaluate the two shared §5 preconditions.

    Args:
        dl_expert_count_fn: returns the count of serving DL experts. Defaults to
            :func:`count_dl_experts` (reads ``models/registry.json``).
        settlement_stats_fn: returns ``(total_ticks, n_domains)``. Defaults to
            :func:`settlement_stats_from_events` (a fail-closed ``sibyl_events``
            query) — so the precondition reflects the real flywheel signal, yet
            still reads ``(0, 0)`` when no DB is reachable (e.g. unit tests).
    """
    count_fn = dl_expert_count_fn or count_dl_experts
    stats_fn = settlement_stats_fn or settlement_stats_from_events
    div_fn = diversity_fn or cohort_diversity_ok

    dl_experts = count_fn()
    settlement_ticks, settlement_domains = stats_fn()
    detail: dict[str, Any] = {
        "dl_experts": dl_experts,
        "min_dl_experts": min_dl_experts,
        "settlement_ticks": settlement_ticks,
        "settlement_domains": settlement_domains,
        "min_settlement_ticks": min_settlement_ticks,
        "min_domains": min_domains,
    }

    if dl_experts < min_dl_experts:
        return Adr005PreconditionResult(False, "insufficient_dl_experts", detail)
    # v1.2: the ≥5 experts must be DIVERSE (decorrelated predictions), not 5 copies
    # of one model. Checked only after the count passes (the diversity read is
    # comparatively expensive). Fail-closed inside div_fn → not diverse holds.
    is_diverse, mean_corr, n_div = div_fn()
    detail.update(
        {
            "diversity_mean_corr": mean_corr,
            "diversity_max_corr_allowed": DIVERSITY_MAX_PAIRWISE_CORR,
            "diversity_experts": n_div,
        }
    )
    # Diverse AND the decorrelated cohort must itself be >= min_dl_experts — a
    # decorrelated 2-of-5 serving sub-cohort is not "≥5 diverse experts serving".
    if not is_diverse or n_div < min_dl_experts:
        return Adr005PreconditionResult(False, "insufficient_diversity", detail)
    if settlement_ticks < min_settlement_ticks or settlement_domains < min_domains:
        return Adr005PreconditionResult(False, "insufficient_settlement_signal", detail)
    return Adr005PreconditionResult(True, None, detail)


__all__ = [
    "DEFAULT_MIN_DL_EXPERTS",
    "DEFAULT_MIN_DOMAINS",
    "DEFAULT_MIN_SETTLEMENT_TICKS",
    "DIVERSITY_MAX_PAIRWISE_CORR",
    "MIN_DIVERSITY_OVERLAP",
    "Adr005PreconditionResult",
    "cohort_diversity_ok",
    "count_dl_experts",
    "dl_expert_model_ids",
    "evaluate_adr005_preconditions",
    "settlement_stats_from_events",
]

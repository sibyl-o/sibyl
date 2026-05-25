"""ADR-005 §5 deploy gate for the deep-hedger NN.

ADR-005 §5 defers shipping learned hedge weights to production until two
preconditions are met:

1. **≥5 diverse DL experts** trained and serving calibrated probabilities in at
   least one production prediction stack (the DirichletStacker re-enable trigger,
   tracked by ``sibyl.domains.crypto.stacker_gate``).
2. **≥100 settlement-conditioned scoring ticks** across at least 3 of the 7
   domains (a rich reward signal).

This module adds a third, hedger-specific precondition:

3. The staged policy's out-of-sample **CVaR₉₅ must beat the analytical
   Black-Scholes delta hedge** by at least ``min_cvar_improvement_pct`` (read
   from the staged ``eval.json``).

The gate is **fail-closed**: any missing signal holds promotion. It changes no
production behavior on its own — :mod:`sibyl.trading.hedging.promote` is the only
caller that acts on the decision, and until the gate passes the configured
weights path stays empty so the OCaml strategy (and the Python futures host) run
their analytical baselines.

Operator escape hatch: ``SIBYL_DEEP_HEDGER_BYPASS_GATE=1`` forces ``passed`` for
offline experiments where the production calibration mismatch is acceptable.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MIN_DL_EXPERTS = 5
DEFAULT_MIN_SETTLEMENT_TICKS = 100
DEFAULT_MIN_DOMAINS = 3
DEFAULT_MIN_CVAR_IMPROVEMENT_PCT = 0.0  # NN must at least match analytical

# (total_ticks, n_domains_with_settlements)
SettlementStatsFn = Callable[[], tuple[int, int]]
DLExpertCountFn = Callable[[], int]


@dataclass(frozen=True)
class HedgerGateDecision:
    """Outcome of one deploy-gate evaluation."""

    passed: bool
    reason: str  # token: passed | bypassed | no_eval | below_eval_margin |
    #                      insufficient_dl_experts | insufficient_settlement_signal
    detail: dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""


def _flag_set(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def env_bypass_set() -> bool:
    """True if ``SIBYL_DEEP_HEDGER_BYPASS_GATE`` is truthy."""
    return _flag_set("SIBYL_DEEP_HEDGER_BYPASS_GATE")


def count_dl_experts(registry_path: str | Path = "models/registry.json") -> int:
    """Count registry entries tagged ``dl_expert`` (ADR-005 Verification (f)).

    Fail-closed: returns 0 on any read/parse error so the gate holds.
    """
    try:
        blob = json.loads(Path(registry_path).read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("hedger gate: registry read failed: %s", exc)
        return 0
    entries: list[dict[str, Any]]
    if isinstance(blob, dict):
        entries = [v for v in blob.values() if isinstance(v, dict)]
    elif isinstance(blob, list):
        entries = [v for v in blob if isinstance(v, dict)]
    else:
        return 0
    return sum(1 for v in entries if "dl_expert" in (v.get("tags") or []))


def _read_eval_report(eval_report: dict[str, Any] | str | Path | None) -> dict[str, Any] | None:
    if eval_report is None:
        return None
    if isinstance(eval_report, dict):
        return eval_report
    path = Path(eval_report)
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("hedger gate: eval report read failed: %s", exc)
        return None
    return parsed if isinstance(parsed, dict) else None


def evaluate_hedger_deploy_gate(
    *,
    eval_report: dict[str, Any] | str | Path | None,
    min_dl_experts: int = DEFAULT_MIN_DL_EXPERTS,
    min_settlement_ticks: int = DEFAULT_MIN_SETTLEMENT_TICKS,
    min_domains: int = DEFAULT_MIN_DOMAINS,
    min_cvar_improvement_pct: float = DEFAULT_MIN_CVAR_IMPROVEMENT_PCT,
    dl_expert_count_fn: DLExpertCountFn | None = None,
    settlement_stats_fn: SettlementStatsFn | None = None,
) -> HedgerGateDecision:
    """Decide whether staged hedge weights may be promoted to production.

    Args:
        eval_report: The staged ``eval.json`` dict (or a path to it) produced by
            the evaluate step. Must carry ``nn_cvar_95``, ``analytical_cvar_95``
            and ``improvement_pct``.
        min_dl_experts: ADR-005 §5 precondition 1 threshold.
        min_settlement_ticks / min_domains: precondition 2 thresholds.
        min_cvar_improvement_pct: hedger-specific precondition — minimum
            out-of-sample CVaR₉₅ improvement over the analytical baseline.
        dl_expert_count_fn: returns the count of serving DL experts. Defaults to
            :func:`count_dl_experts` (reads ``models/registry.json``).
        settlement_stats_fn: returns ``(total_ticks, n_domains)``. Defaults to a
            fail-closed ``(0, 0)`` — production injects a ``sibyl_events`` query.

    Returns:
        A :class:`HedgerGateDecision`. ``passed`` is True only when all four
        checks clear (or the bypass flag is set).
    """
    checked_at = datetime.now(UTC).isoformat()

    if env_bypass_set():
        logger.info("hedger deploy gate bypassed by SIBYL_DEEP_HEDGER_BYPASS_GATE")
        return HedgerGateDecision(
            passed=True,
            reason="bypassed",
            detail={"bypass": True},
            checked_at=checked_at,
        )

    count_fn = dl_expert_count_fn or count_dl_experts
    stats_fn = settlement_stats_fn or (lambda: (0, 0))

    report = _read_eval_report(eval_report)
    dl_experts = count_fn()
    settlement_ticks, settlement_domains = stats_fn()

    detail: dict[str, Any] = {
        "dl_experts": dl_experts,
        "min_dl_experts": min_dl_experts,
        "settlement_ticks": settlement_ticks,
        "settlement_domains": settlement_domains,
        "min_settlement_ticks": min_settlement_ticks,
        "min_domains": min_domains,
        "min_cvar_improvement_pct": min_cvar_improvement_pct,
    }

    # Precondition 3 first — cheapest, and the most common reason to hold during
    # development is "the policy doesn't beat analytical yet".
    if report is None:
        return HedgerGateDecision(
            passed=False, reason="no_eval", detail=detail, checked_at=checked_at
        )
    nn_cvar = report.get("nn_cvar_95")
    analytical_cvar = report.get("analytical_cvar_95")
    improvement = report.get("improvement_pct")
    detail.update(
        {
            "nn_cvar_95": nn_cvar,
            "analytical_cvar_95": analytical_cvar,
            "improvement_pct": improvement,
        }
    )
    if (
        not isinstance(improvement, (int, float))
        or not isinstance(nn_cvar, (int, float))
        or not isinstance(analytical_cvar, (int, float))
        or improvement < min_cvar_improvement_pct
        or nn_cvar > analytical_cvar
    ):
        return HedgerGateDecision(
            passed=False,
            reason="below_eval_margin",
            detail=detail,
            checked_at=checked_at,
        )

    # Precondition 1 — DL expert cohort.
    if dl_experts < min_dl_experts:
        return HedgerGateDecision(
            passed=False,
            reason="insufficient_dl_experts",
            detail=detail,
            checked_at=checked_at,
        )

    # Precondition 2 — settlement signal richness.
    if settlement_ticks < min_settlement_ticks or settlement_domains < min_domains:
        return HedgerGateDecision(
            passed=False,
            reason="insufficient_settlement_signal",
            detail=detail,
            checked_at=checked_at,
        )

    return HedgerGateDecision(passed=True, reason="passed", detail=detail, checked_at=checked_at)


__all__ = [
    "DEFAULT_MIN_CVAR_IMPROVEMENT_PCT",
    "DEFAULT_MIN_DL_EXPERTS",
    "DEFAULT_MIN_DOMAINS",
    "DEFAULT_MIN_SETTLEMENT_TICKS",
    "HedgerGateDecision",
    "count_dl_experts",
    "env_bypass_set",
    "evaluate_hedger_deploy_gate",
]

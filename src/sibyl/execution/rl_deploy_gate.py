"""ADR-005 §5 deploy gate for the PPO RL execution agent.

ADR-005 §5 defers the RL execution agent behind the *same* two preconditions as
the deep-hedger NN (≥5 DL experts serving + ≥100 settlement ticks / ≥3 domains).
This gate reuses ``sibyl.learning.adr005_gate`` for those checks and layers the
execution-specific precondition on top:

* The LOB training corpus must be **ready** (enough distinct trading days) — the
  signal that the trained policy saw a representative sample, surfaced by
  ``RLExecutionTrainer.check_corpus_readiness``.

Like the hedger gate it is fail-closed and enforced by file placement: the
training CLI writes weights to a staging path and only promotes them to the
OCaml-consumed path when this gate passes. Operator escape hatch:
``SIBYL_RL_EXECUTION_BYPASS_GATE=1``.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.learning.adr005_gate import (
    DiversityFn,
    DLExpertCountFn,
    SettlementStatsFn,
    evaluate_adr005_preconditions,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExecutionGateDecision:
    """Outcome of one RL-execution deploy-gate evaluation."""

    passed: bool
    reason: str  # passed | bypassed | corpus_not_ready |
    #              insufficient_dl_experts | insufficient_diversity |
    #              insufficient_settlement_signal
    detail: dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""


def env_bypass_set() -> bool:
    """True if ``SIBYL_RL_EXECUTION_BYPASS_GATE`` is truthy."""
    return os.environ.get("SIBYL_RL_EXECUTION_BYPASS_GATE", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )


def evaluate_execution_deploy_gate(
    *,
    corpus_ready: bool,
    dl_expert_count_fn: DLExpertCountFn | None = None,
    settlement_stats_fn: SettlementStatsFn | None = None,
    diversity_fn: DiversityFn | None = None,
    min_dl_experts: int | None = None,
    min_settlement_ticks: int | None = None,
    min_domains: int | None = None,
) -> ExecutionGateDecision:
    """Decide whether trained RL execution weights may be promoted to production.

    Args:
        corpus_ready: ``RLExecutionTrainer.check_corpus_readiness()[0]`` — the
            execution-specific precondition (representative training sample).
        dl_expert_count_fn / settlement_stats_fn: forwarded to the shared §5
            precondition check; defaults are fail-closed.
        min_*: optional overrides for the shared thresholds.
    """
    checked_at = datetime.now(UTC).isoformat()

    if env_bypass_set():
        logger.info("RL execution deploy gate bypassed by SIBYL_RL_EXECUTION_BYPASS_GATE")
        return ExecutionGateDecision(
            passed=True, reason="bypassed", detail={"bypass": True}, checked_at=checked_at
        )

    detail: dict[str, Any] = {"corpus_ready": corpus_ready}
    if not corpus_ready:
        return ExecutionGateDecision(
            passed=False, reason="corpus_not_ready", detail=detail, checked_at=checked_at
        )

    kwargs: dict[str, Any] = {
        "dl_expert_count_fn": dl_expert_count_fn,
        "settlement_stats_fn": settlement_stats_fn,
        "diversity_fn": diversity_fn,
    }
    if min_dl_experts is not None:
        kwargs["min_dl_experts"] = min_dl_experts
    if min_settlement_ticks is not None:
        kwargs["min_settlement_ticks"] = min_settlement_ticks
    if min_domains is not None:
        kwargs["min_domains"] = min_domains

    pre = evaluate_adr005_preconditions(**kwargs)
    detail.update(pre.detail)
    if not pre.passed:
        return ExecutionGateDecision(
            passed=False,
            reason=pre.reason or "insufficient_dl_experts",
            detail=detail,
            checked_at=checked_at,
        )
    return ExecutionGateDecision(passed=True, reason="passed", detail=detail, checked_at=checked_at)


__all__ = [
    "ExecutionGateDecision",
    "env_bypass_set",
    "evaluate_execution_deploy_gate",
]

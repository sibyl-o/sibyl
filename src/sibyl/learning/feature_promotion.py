"""Auto-promotion rule for FeatureStore candidates.

Closes the candidate→production gap identified in the 2026-04-30
alpha-discovery audit. Candidates currently accumulate as
``tags=["candidate", "llm", domain]`` in FeatureStore but require manual
curation to ever reach production. With this module, the rule is
explicit, testable, and reversible.

Decision rule (per the audit plan):

* **Promote**: candidate's ``mean_shap_importance > P50_active`` AND
  ``PSI_drift_30d < 0.10`` AND ``backtest_IC_delta > 0`` for *N*
  consecutive retrains (default 2). Adds tag ``"adopted"``.
* **Deprecate**: candidate's ``mean_shap_importance < P10_active`` for
  *N* consecutive retrains. Adds tag ``"deprecated"``.
* **Hold** otherwise — wait for next retrain's evidence.

Splits cleanly into pure :func:`evaluate_promotion` (decision logic, no
I/O) and impure :meth:`FeatureStore.auto_promote` (catalog mutation +
lessons row + chat-action emit). The pure half is what gets unit-tested
exhaustively; the impure half is a thin wrapper that calls it.

Why two-of-two-consecutive instead of single-pass: a single retrain's
SHAP/IC values can be noisy. Requiring two consecutive passes filters
out one-off luck while still keeping the loop responsive (≤2 weeks of
evidence at weekly retrain cadence).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


# Default thresholds — caller can override via :class:`PromotionConfig`.
_DEFAULT_PSI_DRIFT_LIMIT = 0.10
_DEFAULT_CONSECUTIVE_PASSES = 2


@dataclass(frozen=True)
class PromotionEvidence:
    """One retrain's worth of evidence for a single candidate.

    Attributes:
        retrain_id: Stable identifier for the retrain pass (e.g. the
            walk-forward fold's commit/timestamp). Used to dedupe — the
            same retrain_id seen twice counts as one pass, not two.
        shap_importance: Candidate's mean SHAP importance.
        shap_p50_of_active: P50 of active production features' SHAP for
            the same retrain.
        shap_p10_of_active: P10 of active features' SHAP.
        psi_drift_30d: Population-Stability-Index over the last 30d
            window.
        backtest_ic_delta: IC change from holding the candidate vs not.
            Positive = candidate adds signal.
    """

    retrain_id: str
    shap_importance: float
    shap_p50_of_active: float
    shap_p10_of_active: float
    psi_drift_30d: float
    backtest_ic_delta: float


@dataclass(frozen=True)
class PromotionConfig:
    """Tunables for the promotion rule."""

    psi_drift_limit: float = _DEFAULT_PSI_DRIFT_LIMIT
    consecutive_passes_required: int = _DEFAULT_CONSECUTIVE_PASSES


@dataclass(frozen=True)
class PromotionDecision:
    """Decision plus the evidence that justified it."""

    name: str
    action: str  # "promote" | "deprecate" | "hold"
    reason: str  # short tag suitable for a lessons row
    consecutive_passes: int
    evidence_count: int
    last_evidence: PromotionEvidence | None
    tag_changes: list[str] = field(default_factory=list)


def evaluate_promotion(
    name: str,
    evidence_history: list[PromotionEvidence],
    *,
    current_tags: list[str] | None = None,
    config: PromotionConfig | None = None,
) -> PromotionDecision:
    """Pure decision function for one candidate.

    Args:
        name: Candidate feature name (matches FeatureStore catalog name).
        evidence_history: Newest-LAST list of evidence rows. Older rows
            don't matter once we have *N* consecutive promote-passing or
            *N* consecutive deprecate-triggering rows.
        current_tags: Existing tags on the candidate (e.g. ``["candidate",
            "llm", "crypto"]``). If already ``"adopted"`` or
            ``"deprecated"``, the decision is ``"hold"`` — terminal
            states are sticky to keep the lifecycle log clean.
        config: Optional override for thresholds.

    Returns:
        :class:`PromotionDecision`.
    """
    cfg = config or PromotionConfig()
    tags = list(current_tags or [])
    last = evidence_history[-1] if evidence_history else None

    # Sticky terminal states — once promoted/deprecated, hold.
    if "adopted" in tags or "deprecated" in tags:
        return PromotionDecision(
            name=name,
            action="hold",
            reason="terminal_state",
            consecutive_passes=0,
            evidence_count=len(evidence_history),
            last_evidence=last,
        )

    # Dedupe by retrain_id so the caller can re-submit without inflating
    # the counter (idempotent re-runs are friendly).
    seen_ids: set[str] = set()
    deduped: list[PromotionEvidence] = []
    for ev in evidence_history:
        if ev.retrain_id in seen_ids:
            continue
        seen_ids.add(ev.retrain_id)
        deduped.append(ev)

    if not deduped:
        return PromotionDecision(
            name=name,
            action="hold",
            reason="no_evidence",
            consecutive_passes=0,
            evidence_count=0,
            last_evidence=None,
        )

    # Walk newest → backward, count contiguous promote-passing rows.
    promote_streak = _streak(deduped, _passes_promote_rule, cfg)
    deprecate_streak = _streak(deduped, _passes_deprecate_rule, cfg)

    if promote_streak >= cfg.consecutive_passes_required:
        return PromotionDecision(
            name=name,
            action="promote",
            reason="shap_above_p50_psi_ok_ic_positive",
            consecutive_passes=promote_streak,
            evidence_count=len(deduped),
            last_evidence=deduped[-1],
            tag_changes=["adopted"],
        )

    if deprecate_streak >= cfg.consecutive_passes_required:
        return PromotionDecision(
            name=name,
            action="deprecate",
            reason="shap_below_p10",
            consecutive_passes=deprecate_streak,
            evidence_count=len(deduped),
            last_evidence=deduped[-1],
            tag_changes=["deprecated"],
        )

    return PromotionDecision(
        name=name,
        action="hold",
        reason="streak_insufficient",
        consecutive_passes=max(promote_streak, deprecate_streak),
        evidence_count=len(deduped),
        last_evidence=deduped[-1],
    )


def _streak(
    history: list[PromotionEvidence],
    predicate: Any,
    cfg: PromotionConfig,
) -> int:
    """Count contiguous newest-end rows where ``predicate(row, cfg)`` is true."""
    streak = 0
    for ev in reversed(history):
        if predicate(ev, cfg):
            streak += 1
        else:
            break
    return streak


def _passes_promote_rule(ev: PromotionEvidence, cfg: PromotionConfig) -> bool:
    return (
        ev.shap_importance > ev.shap_p50_of_active
        and ev.psi_drift_30d < cfg.psi_drift_limit
        and ev.backtest_ic_delta > 0
    )


def _passes_deprecate_rule(ev: PromotionEvidence, cfg: PromotionConfig) -> bool:
    return ev.shap_importance < ev.shap_p10_of_active

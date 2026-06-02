"""Flywheel-based validation gate for the bracket-aware crypto cohort (Phase B).

After the bracket remediation closes the loop (PR1-5), each v17 challenger's
band predictions settle against Kalshi ground truth and land in
``validator_outcomes.jsonl``. This module scores each challenger's
band-prediction skill from those outcomes (reusing
``score_round_for_binary_challenger``) and decides whether a retrained candidate
may auto-promote paper→shadow.

Promotion asymmetry (ADR-005): paper→shadow is autonomous and gated here;
shadow→live always requires operator ``/promote_from_shadow``. This gate only
ever returns the paper→shadow decision.

IC note: the scorer returns ``ic = 1 - Brier``. For sparse bracket outcomes
(most narrow brackets settle NO) a trivial always-low prediction already scores
a high absolute IC, so the *relative* comparison (candidate must beat the
incumbent by a margin, with enough settled observations) is the load-bearing
criterion, not an absolute IC floor.
"""

from __future__ import annotations

from dataclasses import dataclass

from sibyl.research.tournament import score_round_for_binary_challenger

DEFAULT_OUTCOMES_PATH = "data/validator_outcomes.jsonl"


@dataclass
class ChallengerScore:
    model_id: str
    ic: float | None
    n_observations: int
    n_tickers: int
    notes: str = ""


@dataclass
class PromoteDecision:
    model_id: str
    promote: bool
    reason: str
    candidate_ic: float | None
    incumbent_ic: float | None
    n_observations: int


def score_cohort(
    *,
    model_ids: list[str],
    as_of: str,
    outcomes_path: str = DEFAULT_OUTCOMES_PATH,
    domain: str = "crypto",
    window_days: int = 30,
) -> dict[str, ChallengerScore]:
    """Per-challenger band-prediction score from settled flywheel outcomes."""
    scores: dict[str, ChallengerScore] = {}
    for model_id in model_ids:
        rr = score_round_for_binary_challenger(
            challenger_name=model_id,
            as_of=as_of,
            domain=domain,
            window_days=window_days,
            outcomes_path=outcomes_path,
            model_id_filter=model_id,
        )
        scores[model_id] = ChallengerScore(
            model_id=model_id,
            ic=rr.ic,
            n_observations=rr.n_observations,
            n_tickers=rr.n_tickers,
            notes=rr.notes,
        )
    return scores


def decide_promotion(
    candidate: ChallengerScore,
    incumbent: ChallengerScore | None,
    *,
    min_observations: int = 100,
    min_ic_improvement: float = 0.005,
    min_ic_floor: float = 0.0,
) -> PromoteDecision:
    """Auto-promote (paper→shadow) decision for a retrained candidate.

    Promotes iff: enough settled observations (``min_observations``, per ADR-004
    §7), a real IC, clears ``min_ic_floor``, AND beats the incumbent's IC by at
    least ``min_ic_improvement`` (or there is no incumbent and the floor is met).
    """
    inc_ic = incumbent.ic if incumbent is not None else None

    if candidate.ic is None or candidate.n_observations < min_observations:
        return PromoteDecision(
            candidate.model_id,
            False,
            f"insufficient evidence: n_obs={candidate.n_observations} "
            f"(need {min_observations}), ic={candidate.ic}",
            candidate.ic,
            inc_ic,
            candidate.n_observations,
        )

    if candidate.ic < min_ic_floor:
        return PromoteDecision(
            candidate.model_id,
            False,
            f"candidate ic={candidate.ic:.4f} below floor {min_ic_floor}",
            candidate.ic,
            inc_ic,
            candidate.n_observations,
        )

    # An incumbent that EXISTS but lacks a score (too few settled outcomes) must
    # NOT fall through to the no-incumbent auto-promote branch — that would
    # silently drop the comparative gate. Defer instead.
    if incumbent is not None and inc_ic is None:
        return PromoteDecision(
            candidate.model_id,
            False,
            f"incumbent {incumbent.model_id} present but unscored "
            f"(n_obs={incumbent.n_observations}); deferring — cannot compare",
            candidate.ic,
            inc_ic,
            candidate.n_observations,
        )

    if incumbent is not None and inc_ic is not None:
        if candidate.ic <= inc_ic + min_ic_improvement:
            return PromoteDecision(
                candidate.model_id,
                False,
                f"candidate ic={candidate.ic:.4f} does not beat incumbent "
                f"{inc_ic:.4f} by {min_ic_improvement}",
                candidate.ic,
                inc_ic,
                candidate.n_observations,
            )
        return PromoteDecision(
            candidate.model_id,
            True,
            f"candidate ic={candidate.ic:.4f} beats incumbent {inc_ic:.4f} "
            f"(+{candidate.ic - inc_ic:.4f}) over n_obs={candidate.n_observations}",
            candidate.ic,
            inc_ic,
            candidate.n_observations,
        )

    return PromoteDecision(
        candidate.model_id,
        True,
        f"no incumbent; candidate ic={candidate.ic:.4f} clears floor over "
        f"n_obs={candidate.n_observations}",
        candidate.ic,
        inc_ic,
        candidate.n_observations,
    )

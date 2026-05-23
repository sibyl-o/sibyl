"""DirichletStacker Brier-skill gate (B1).

The crypto DirichletStacker was trained on the full 16-expert input
shape but in production currently receives only ``{ml, bs}`` (0/15 DL
experts have shipped to live inference). The safe-flag
``SIBYL_CRYPTO_STACKER_ENABLED`` lets an operator turn the path back
on, but turning it on *now* would feed the stacker a deficient input
vector with re-normalised weights but drifted calibration — false
confidence in either direction.

This module is the brain that decides "is the v17 cohort settled
enough that flipping the safe-flag is safe to do automatically?".

Gate semantics
--------------

* The flag must be set: ``SIBYL_CRYPTO_STACKER_ENABLED=1`` (existing).
* AND at least one v17 cohort architecture
  (``crypto_{tft,mamba,itransformer,kan,wavenet}_v17``) must have:
  - ``mean_ic > baseline_ic + min_brier_skill`` (Brier-skill > 0 vs
    the production v16b baseline, where ``ic = 1 - brier_score``)
  - ``n_observations >= min_settled`` aggregated over its rounds.
* Operator escape hatch: ``SIBYL_CRYPTO_STACKER_BYPASS_GATE=1`` skips
  the per-arch check. Use only for offline experiments where you know
  the production calibration mismatch is acceptable.

The gate is read-only (loads the persisted tournament state from disk)
so it's cheap to call. Production callers cache the decision for ~15
minutes to amortise the JSON read.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover — typing only
    from sibyl.research.tournament import Tournament

logger = logging.getLogger(__name__)


COHORT_MEMBERS: tuple[str, ...] = (
    "crypto_tft_v17",
    "crypto_mamba_v17",
    "crypto_itransformer_v17",
    "crypto_kan_v17",
    "crypto_wavenet_v17",
)

DEFAULT_MIN_BRIER_SKILL = 0.0  # mean_ic > baseline ↔ brier_skill > 0
DEFAULT_MIN_SETTLED = 30


@dataclass(frozen=True)
class StackerGateDecision:
    """Outcome of one Brier-skill gate evaluation.

    Carries enough detail that an operator reading the daemon log can
    diagnose *why* the gate held without re-running it: which cohort
    members exist, how many settlements each has, what mean_ic each
    sits at.
    """

    passed: bool
    reason: str  # token: passed | bypassed | flag_off | no_cohort_members |
    #                       insufficient_samples | below_brier_threshold |
    #                       no_leaderboard | gate_error
    qualifying_members: tuple[str, ...] = ()
    detail: dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""  # ISO 8601


def _flag_set(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def env_flag_set() -> bool:
    """True if ``SIBYL_CRYPTO_STACKER_ENABLED`` is set to a truthy value."""
    return _flag_set("SIBYL_CRYPTO_STACKER_ENABLED")


def env_bypass_set() -> bool:
    """True if ``SIBYL_CRYPTO_STACKER_BYPASS_GATE`` is set — operator escape hatch."""
    return _flag_set("SIBYL_CRYPTO_STACKER_BYPASS_GATE")


def evaluate_stacker_brier_gate(
    *,
    tournament: Tournament | None = None,
    min_brier_skill: float = DEFAULT_MIN_BRIER_SKILL,
    min_settled: int = DEFAULT_MIN_SETTLED,
    cohort_members: Iterable[str] = COHORT_MEMBERS,
) -> StackerGateDecision:
    """Evaluate whether the v17 cohort has earned the stacker re-enable.

    Args:
        tournament: Optional injected ``Tournament`` (for tests). Defaults
            to a fresh ``CryptoTournament()`` which reads the persisted
            crypto state file.
        min_brier_skill: How far above the tournament baseline a member's
            ``mean_ic`` must sit to count as a "winner". 0.0 means "any
            improvement over the production v16b baseline".
        min_settled: Minimum aggregate ``n_observations`` across the
            member's rounds. 30 is the conventional threshold for
            "the Brier estimate is no longer dominated by sampling
            noise" — small enough to be reachable on multi-week paper
            volumes, large enough that one lucky week can't carry it.
        cohort_members: Names to scope the gate to. Defaults to the 5
            v17 architectures; tests can pass any subset.

    Returns:
        ``StackerGateDecision`` — read ``.passed`` for the boolean
        outcome and ``.reason`` for the structured-log token.
    """
    checked_at = datetime.now(UTC).isoformat()

    if env_bypass_set():
        logger.info(
            "stacker brier gate bypassed by SIBYL_CRYPTO_STACKER_BYPASS_GATE",
        )
        return StackerGateDecision(
            passed=True,
            reason="bypassed",
            qualifying_members=tuple(cohort_members),
            detail={"bypass": True},
            checked_at=checked_at,
        )

    if tournament is None:
        # Local import — keeps module load light and avoids a circular
        # dependency at the crypto package boundary.
        from sibyl.research.tournament import CryptoTournament

        tournament = CryptoTournament()

    try:
        leaderboard = tournament.compute_leaderboard()
    except Exception as exc:  # noqa: BLE001 — fail-safe gate
        logger.warning("stacker brier gate: leaderboard load failed: %s", exc)
        return StackerGateDecision(
            passed=False,
            reason="gate_error",
            detail={"error": str(exc)},
            checked_at=checked_at,
        )

    baseline_ic = tournament.baseline_ic
    if not leaderboard:
        return StackerGateDecision(
            passed=False,
            reason="no_leaderboard",
            detail={"baseline_ic": baseline_ic},
            checked_at=checked_at,
        )

    member_set = set(cohort_members)
    members_detail: dict[str, Any] = {}
    qualifying: list[str] = []

    for entry in leaderboard:
        if entry.challenger_name not in member_set:
            continue
        rounds = tournament.rounds_for(entry.challenger_name)
        n_obs = sum(r.n_observations for r in rounds if r.ic is not None)
        threshold = baseline_ic + min_brier_skill
        member_passes = (
            entry.mean_ic is not None and entry.mean_ic > threshold and n_obs >= min_settled
        )
        members_detail[entry.challenger_name] = {
            "mean_ic": entry.mean_ic,
            "n_observations": n_obs,
            "threshold": threshold,
            "passes": member_passes,
        }
        if member_passes:
            qualifying.append(entry.challenger_name)

    detail = {
        "baseline_ic": baseline_ic,
        "min_brier_skill": min_brier_skill,
        "min_settled": min_settled,
        "members": members_detail,
    }

    if not members_detail:
        return StackerGateDecision(
            passed=False,
            reason="no_cohort_members",
            detail=detail,
            checked_at=checked_at,
        )

    if qualifying:
        return StackerGateDecision(
            passed=True,
            reason="passed",
            qualifying_members=tuple(qualifying),
            detail=detail,
            checked_at=checked_at,
        )

    # Distinguish "still warming up" from "warmed up but failing".
    # The former resolves itself; the latter is a signal that the
    # safe-flag should stay off.
    insufficient = all(m["n_observations"] < min_settled for m in members_detail.values())
    return StackerGateDecision(
        passed=False,
        reason="insufficient_samples" if insufficient else "below_brier_threshold",
        detail=detail,
        checked_at=checked_at,
    )


__all__ = [
    "COHORT_MEMBERS",
    "DEFAULT_MIN_BRIER_SKILL",
    "DEFAULT_MIN_SETTLED",
    "StackerGateDecision",
    "env_bypass_set",
    "env_flag_set",
    "evaluate_stacker_brier_gate",
]

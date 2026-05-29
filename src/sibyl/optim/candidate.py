"""Dataclasses shared across the optimization loop, gates, and PR step.

A :class:`Candidate` is one mutated version of an artifact's optimizable values
(symbol → new text). The loop scores candidates, the gate stack vets the winner,
and the PR step renders the winner's diff. :class:`Trace` records per-eval-item
outcomes (the failures feed the reflective mutator). :class:`Lineage` is the full
parent-linked history of a run, recorded in the audit trail.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace
from typing import Any


@dataclass(frozen=True)
class Trace:
    """One eval item's outcome under a candidate.

    ``ok`` is whether the artifact produced schema-valid output for this item
    (drives the semantic-preservation gate); ``score`` is the item's contribution
    to the reward when meaningful (may be ``None`` for aggregate-only rewards);
    ``detail`` carries the failure reason (parse error / out-of-range field /
    missed label) so the mutator can reflect on *why* an item scored poorly.
    """

    item_id: str
    ok: bool
    score: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Candidate:
    """One mutated artifact value plus its evaluation results.

    ``value`` maps each optimizable symbol name to its full replacement text.
    Treat it as immutable (it is the identity of the candidate). ``reward`` is the
    train/dev fitness used for selection; ``holdout_reward`` is filled only for the
    winner (by the fitness gate) on the frozen holdout split. ``diff_size`` (added +
    removed diff lines vs the seed) is the Pareto secondary objective — at equal
    reward, a smaller edit dominates.
    """

    candidate_id: str
    parent_id: str | None
    generation: int
    value: dict[str, str]
    reward: float | None = None
    holdout_reward: float | None = None
    diff_size: int | None = None
    traces: tuple[Trace, ...] = ()

    def with_results(
        self,
        *,
        reward: float | None = None,
        holdout_reward: float | None = None,
        diff_size: int | None = None,
        traces: tuple[Trace, ...] | None = None,
    ) -> Candidate:
        """Return a copy with evaluation results attached (frozen-safe update)."""
        return replace(
            self,
            reward=self.reward if reward is None else reward,
            holdout_reward=self.holdout_reward if holdout_reward is None else holdout_reward,
            diff_size=self.diff_size if diff_size is None else diff_size,
            traces=self.traces if traces is None else traces,
        )


def make_candidate_id(*, generation: int, index: int, value: dict[str, str]) -> str:
    """Deterministic candidate id from position + content hash.

    Deterministic (no RNG / time) so a run with a fixed seed is reproducible and
    resumable. The content hash disambiguates same-position candidates and lets
    the loop dedupe identical mutations.
    """
    payload = "\x00".join(f"{k}={value[k]}" for k in sorted(value))
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:8]
    return f"g{generation}-i{index}-{digest}"


@dataclass(frozen=True)
class Lineage:
    """Full parent-linked history of an optimization run."""

    seed_id: str
    candidates: tuple[Candidate, ...]
    best_id: str

    def best(self) -> Candidate:
        return self.get(self.best_id)

    def seed(self) -> Candidate:
        return self.get(self.seed_id)

    def get(self, candidate_id: str) -> Candidate:
        for c in self.candidates:
            if c.candidate_id == candidate_id:
                return c
        raise KeyError(f"candidate {candidate_id!r} not in lineage")

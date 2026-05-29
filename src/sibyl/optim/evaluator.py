"""Evaluator — wraps an externally-supplied reward over a frozen eval set.

The harness owns the *loop*; the reward semantics live in the reward layer
(``sibyl.optim.rewards``). An :class:`Evaluator` is the thin seam between them:
it holds the (train) ``eval_items`` and (frozen) ``holdout_items`` and calls the
reward's ``score_fn(value, items)`` to produce a scalar reward plus per-item
:class:`~sibyl.optim.candidate.Trace` records. It never mutates the eval set.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sibyl.optim.candidate import Trace


@dataclass(frozen=True)
class ScoreResult:
    """A reward plus the per-item traces that explain it."""

    reward: float
    traces: tuple[Trace, ...] = field(default_factory=tuple)


# (value, items) -> ScoreResult. ``value`` is symbol→text; ``items`` is an opaque
# sequence the reward layer understands (the eval panel rows).
ScoreFn = Callable[[dict[str, str], Sequence[Any]], ScoreResult]


class Evaluator:
    """Scores candidate values on the train (dev) split and the holdout split."""

    def __init__(
        self,
        *,
        score_fn: ScoreFn,
        eval_items: Sequence[Any],
        holdout_items: Sequence[Any] = (),
    ) -> None:
        self._score_fn = score_fn
        self._eval_items = tuple(eval_items)
        self._holdout_items = tuple(holdout_items)

    @property
    def n_eval(self) -> int:
        return len(self._eval_items)

    @property
    def n_holdout(self) -> int:
        return len(self._holdout_items)

    def evaluate(self, value: dict[str, str]) -> ScoreResult:
        """Score on the train/dev split (used for in-loop selection)."""
        return self._score_fn(value, self._eval_items)

    def evaluate_holdout(self, value: dict[str, str]) -> ScoreResult:
        """Score on the frozen holdout split (used only by the fitness gate)."""
        if not self._holdout_items:
            # No holdout configured — fall back to the train split so the gate
            # still has a number (callers should configure a holdout in prod).
            return self._score_fn(value, self._eval_items)
        return self._score_fn(value, self._holdout_items)


__all__ = ["Evaluator", "ScoreFn", "ScoreResult"]

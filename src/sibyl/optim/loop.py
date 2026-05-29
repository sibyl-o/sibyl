"""The in-house GEPA control loop.

Genetic-Pareto reflective evolution, kept deliberately small:

1. Seed the population with the artifact's current values (generation 0) and score
   it — that reward is the baseline.
2. Each generation, reflect off the best-reward candidate, ask the
   :class:`~sibyl.optim.mutator.ReflectiveMutator` for ``population_size``
   children, render each child's diff, and score it.
3. Maintain a Pareto frontier over (reward maximize, diff_size minimize) — at equal
   reward a smaller edit dominates, which both serves the diff-size gate and biases
   the winner toward minimal, reviewable changes.
4. Stop on budget exhaustion or ``early_stop_patience`` generations without
   improvement. Return the frontier's best-reward candidate plus the full lineage.

The loop opens no PRs and writes no files; it is pure given its injected mutator
and evaluator (deterministic for a fixed ``rng_seed`` + deterministic LLM seam).
"""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass

from sibyl.optim.artifact import Artifact, diff_size
from sibyl.optim.candidate import Candidate, Lineage, make_candidate_id
from sibyl.optim.evaluator import Evaluator
from sibyl.optim.mutator import ReflectiveMutator

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OptimizeBudget:
    """Caps on an optimization run."""

    max_generations: int = 6
    population_size: int = 4
    max_candidates: int = 64
    early_stop_patience: int = 2
    min_improvement: float = 1e-4


def _reward_or(c: Candidate, default: float) -> float:
    return c.reward if c.reward is not None else default


def pareto_frontier(candidates: list[Candidate]) -> list[Candidate]:
    """Non-dominated set over (reward maximize, diff_size minimize)."""
    scored = [c for c in candidates if c.reward is not None]
    if not scored:
        return list(candidates)
    frontier: list[Candidate] = []
    for c in scored:
        c_reward = c.reward
        assert c_reward is not None  # filtered above; narrows for mypy
        c_diff = c.diff_size or 0
        dominated = False
        for other in scored:
            if other is c:
                continue
            o_reward = other.reward
            assert o_reward is not None
            o_diff = other.diff_size or 0
            no_worse = o_reward >= c_reward and o_diff <= c_diff
            strictly_better = o_reward > c_reward or o_diff < c_diff
            if no_worse and strictly_better:
                dominated = True
                break
        if not dominated:
            frontier.append(c)
    return frontier


def _select_winner(frontier: list[Candidate]) -> Candidate:
    # Highest reward; ties broken toward the smaller diff.
    return max(
        frontier,
        key=lambda c: (_reward_or(c, float("-inf")), -(c.diff_size or 0)),
    )


def optimize(
    *,
    artifact: Artifact,
    mutator: ReflectiveMutator,
    evaluator: Evaluator,
    budget: OptimizeBudget = OptimizeBudget(),
    rng_seed: int = 0,
) -> tuple[Candidate, Lineage]:
    """Evolve ``artifact``'s values and return ``(winner, lineage)``.

    ``winner`` is the Pareto-frontier candidate with the best dev reward (smaller
    diff breaks ties). It carries no holdout reward yet — the fitness gate scores
    that on the frozen split before any PR is opened.
    """
    rng = random.Random(rng_seed)

    seed_value = dict(artifact.read())
    seed_score = evaluator.evaluate(seed_value)
    seed = Candidate(
        candidate_id=make_candidate_id(generation=0, index=0, value=seed_value),
        parent_id=None,
        generation=0,
        value=seed_value,
        reward=seed_score.reward,
        diff_size=0,
        traces=seed_score.traces,
    )
    population: list[Candidate] = [seed]
    best = seed
    stale = 0
    logger.info("optim: seed reward=%.6f (n_eval=%d)", seed.reward or 0.0, evaluator.n_eval)

    for gen in range(1, budget.max_generations + 1):
        if len(population) >= budget.max_candidates:
            logger.info("optim: hit max_candidates=%d, stopping", budget.max_candidates)
            break
        remaining = budget.max_candidates - len(population)
        n = min(budget.population_size, remaining)
        child_values = mutator.propose(best.value, best.traces, n, rng=rng)
        if not child_values:
            logger.info("optim: gen %d produced no parseable mutations", gen)
            stale += 1
            if stale >= budget.early_stop_patience:
                break
            continue

        improved = False
        for idx, cv in enumerate(child_values):
            dsize = diff_size(artifact.render_diff(cv))
            score = evaluator.evaluate(cv)
            child = Candidate(
                candidate_id=make_candidate_id(generation=gen, index=idx, value=cv),
                parent_id=best.candidate_id,
                generation=gen,
                value=cv,
                reward=score.reward,
                diff_size=dsize,
                traces=score.traces,
            )
            population.append(child)
            threshold = _reward_or(best, float("-inf")) + budget.min_improvement
            if child.reward is not None and child.reward > threshold:
                best = child
                improved = True

        logger.info(
            "optim: gen %d — %d children, best reward=%.6f%s",
            gen,
            len(child_values),
            best.reward or 0.0,
            " (improved)" if improved else "",
        )
        stale = 0 if improved else stale + 1
        if stale >= budget.early_stop_patience:
            logger.info("optim: early stop after %d stale generations", stale)
            break

    frontier = pareto_frontier(population)
    winner = _select_winner(frontier)
    lineage = Lineage(
        seed_id=seed.candidate_id,
        candidates=tuple(population),
        best_id=winner.candidate_id,
    )
    return winner, lineage


__all__ = ["OptimizeBudget", "optimize", "pareto_frontier"]

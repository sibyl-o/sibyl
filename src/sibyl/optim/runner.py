"""End-to-end optimization orchestrator.

Ties the pieces together: ``optimize()`` evolves the artifact, the winner is
scored on the frozen holdout, the gate stack vets it, and — only if every gate
passes — a draft PR is opened. Every run is recorded to ``data/prompt_optim/``.

This is the single testable entrypoint behind the CLI (the Typer layer just parses
args). It takes a :class:`~sibyl.optim.rewards.RewardBundle` directly, so it can be
exercised offline with a fake bundle.
"""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sibyl.optim.artifact import Artifact
from sibyl.optim.candidate import Candidate, Lineage
from sibyl.optim.evaluator import Evaluator
from sibyl.optim.gates import GateReport, run_gate_stack
from sibyl.optim.loop import OptimizeBudget, optimize
from sibyl.optim.mutator import DEFAULT_MUTATOR_MODEL, ReflectiveMutator
from sibyl.optim.pr_step import open_optimization_pr
from sibyl.optim.registry import (
    CandidateRecord,
    OptimizationRun,
    active_bypass_flags,
    new_run_id,
    record_run,
)
from sibyl.optim.rewards import RewardBundle

logger = logging.getLogger(__name__)

SubprocessRunner = Callable[..., "subprocess.CompletedProcess[str]"]


@dataclass(frozen=True)
class OptimizationResult:
    """Outcome of a full :func:`run_optimization` invocation."""

    winner: Candidate
    lineage: Lineage
    baseline_reward: float | None
    holdout_reward: float | None
    gate_report: GateReport
    diff: str
    pr_url: str | None
    run: OptimizationRun


def run_optimization(
    *,
    artifact: Artifact,
    reward: RewardBundle,
    repo_dir: Path | str,
    budget: OptimizeBudget = OptimizeBudget(),
    mutator: ReflectiveMutator | None = None,
    mutator_model: str = DEFAULT_MUTATOR_MODEL,
    rng_seed: int = 0,
    open_pr: bool = True,
    today: date | None = None,
    subprocess_runner: SubprocessRunner = subprocess.run,
    gate_kwargs: dict[str, Any] | None = None,
    eval_set_hash: str = "",
    persist: bool = True,
) -> OptimizationResult:
    """Evolve → holdout-score → gate → (maybe) draft PR → record."""
    mutator = mutator or ReflectiveMutator()
    evaluator = Evaluator(
        score_fn=reward.score_fn,
        eval_items=reward.eval_items,
        holdout_items=reward.holdout_items,
    )

    winner, lineage = optimize(
        artifact=artifact,
        mutator=mutator,
        evaluator=evaluator,
        budget=budget,
        rng_seed=rng_seed,
    )
    baseline_reward = lineage.seed().reward

    # Score the winner on the frozen holdout (the gate's fitness signal).
    holdout_reward = evaluator.evaluate_holdout(winner.value).reward
    winner = winner.with_results(holdout_reward=holdout_reward)

    diff = artifact.render_diff(winner.value)
    gate_report = run_gate_stack(
        artifact=artifact,
        value=winner.value,
        diff=diff,
        baseline_reward=baseline_reward if baseline_reward is not None else 0.0,
        holdout_reward=holdout_reward if holdout_reward is not None else 0.0,
        smoke_eval_fn=reward.smoke_eval_fn,
        repo_dir=repo_dir,
        subprocess_runner=subprocess_runner,
        **(gate_kwargs or {}),
    )

    pr_url: str | None = None
    if gate_report.passed and open_pr and diff:
        pr = open_optimization_pr(
            artifact=artifact,
            winner=winner,
            lineage=lineage,
            gate_report=gate_report,
            baseline_reward=baseline_reward,
            repo_dir=repo_dir,
            mutator_model=mutator_model,
            eval_set_hash=eval_set_hash,
            today=today,
            subprocess_runner=subprocess_runner,
        )
        pr_url = pr.pr_url
        if pr_url is None:
            logger.warning("run_optimization: gate passed but PR open failed (%s)", pr.error)

    n_gen = max((c.generation for c in lineage.candidates), default=0)
    run = OptimizationRun(
        run_id=new_run_id(getattr(artifact, "key", "artifact")),
        artifact_key=getattr(artifact, "key", "artifact"),
        started_at=datetime.now(UTC).isoformat(),
        baseline_reward=baseline_reward,
        winner_reward=winner.reward,
        winner_holdout_reward=holdout_reward,
        winner_candidate_id=winner.candidate_id,
        n_candidates=len(lineage.candidates),
        n_generations=n_gen,
        diff_size=winner.diff_size or 0,
        gate_report=gate_report.to_dict(),
        pr_url=pr_url,
        eval_set_hash=eval_set_hash,
        mutator_model=mutator_model,
        bypass_flags=active_bypass_flags(),
        lineage=[
            CandidateRecord(
                candidate_id=c.candidate_id,
                parent_id=c.parent_id,
                generation=c.generation,
                reward=c.reward,
                diff_size=c.diff_size,
            )
            for c in lineage.candidates
        ],
    )
    if persist:
        record_run(run, base_dir=Path(repo_dir) / "data" / "prompt_optim")

    return OptimizationResult(
        winner=winner,
        lineage=lineage,
        baseline_reward=baseline_reward,
        holdout_reward=holdout_reward,
        gate_report=gate_report,
        diff=diff,
        pr_url=pr_url,
        run=run,
    )


__all__ = ["OptimizationResult", "run_optimization"]

"""PROMPT_OPTIMIZE research-queue consumer — the autonomous-cadence path.

Closes the loop so prompt optimization can run unattended like the other Sibyl
flywheels: an operator (or a future scheduler) enqueues a ``PROMPT_OPTIMIZE``
ticket naming an artifact; this consumer claims it, runs :func:`run_optimization`,
opens a draft PR (human review still required to merge), and writes the outcome
back to the ticket. Modeled on ``research.explain_consumer``'s claim → process →
complete loop.

``run_fn`` and the queue are injected seams so the consumer is unit-tested with a
fake queue + fake runner (no PG, no LLM, no git).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KIND = "PROMPT_OPTIMIZE"
WORKER_ID = "prompt-optimize-consumer"

# (artifact_key, repo_dir, payload, today) -> OptimizationResult
RunFn = Callable[..., Any]


def _default_run(
    *, artifact_key: str, repo_dir: Path | str, payload: dict[str, Any], today: date | None
) -> Any:
    from sibyl.optim.loop import OptimizeBudget
    from sibyl.optim.rewards import build_artifact, get_reward
    from sibyl.optim.runner import run_optimization

    artifact = build_artifact(artifact_key, repo_dir=repo_dir)
    reward = get_reward(artifact_key, repo_dir=repo_dir)
    budget = OptimizeBudget(
        max_generations=int(payload.get("max_generations", 6)),
        population_size=int(payload.get("population", 4)),
        max_candidates=int(payload.get("max_candidates", 64)),
    )
    return run_optimization(
        artifact=artifact,
        reward=reward,
        repo_dir=repo_dir,
        budget=budget,
        rng_seed=int(payload.get("seed", 0)),
        open_pr=bool(payload.get("open_pr", True)),
        today=today,
    )


def enqueue_optimization(queue: Any, artifact_key: str, *, priority: int = 5, **opts: Any) -> int:
    """Enqueue a PROMPT_OPTIMIZE ticket for ``artifact_key``; return the ticket id.

    ``opts`` (max_generations / population / max_candidates / seed / open_pr) ride
    along in the payload and tune the run.
    """
    payload = {"artifact_key": artifact_key, **opts}
    return int(queue.enqueue(KIND, payload, priority=priority))


def claim_and_run(
    queue: Any,
    *,
    repo_dir: Path | str,
    run_fn: RunFn | None = None,
    worker_id: str = WORKER_ID,
    today: date | None = None,
) -> dict[str, Any] | None:
    """Claim one PROMPT_OPTIMIZE ticket and run it. Returns the outcome, or None.

    Never raises: a run failure (unknown artifact, missing eval panel, LLM down)
    marks the ticket ``failed`` (no retry) and returns an ``{"error": ...}`` dict.
    """
    run_fn = run_fn or _default_run
    ticket = queue.claim_next([KIND], worker_id=worker_id)
    if ticket is None:
        return None

    payload = ticket.payload or {}
    artifact_key = payload.get("artifact_key")
    try:
        if not artifact_key:
            raise ValueError("PROMPT_OPTIMIZE ticket missing 'artifact_key' in payload")
        result = run_fn(artifact_key=artifact_key, repo_dir=repo_dir, payload=payload, today=today)
        outcome = {
            "artifact_key": artifact_key,
            "run_id": result.run.run_id,
            "baseline_reward": result.baseline_reward,
            "winner_holdout_reward": result.holdout_reward,
            "gate_passed": result.gate_report.passed,
            "first_failure": result.gate_report.first_failure,
            "pr_url": result.pr_url,
        }
        queue.complete(ticket.ticket_id, outcome, evidence_uri=result.pr_url)
        logger.info(
            "prompt-optimize: ticket %s %s — gate_passed=%s pr=%s",
            ticket.ticket_id,
            artifact_key,
            outcome["gate_passed"],
            outcome["pr_url"],
        )
        return outcome
    except Exception as exc:  # noqa: BLE001 — surface as a failed ticket, never crash the loop
        logger.warning(
            "prompt-optimize: ticket %s (%s) failed: %s",
            ticket.ticket_id,
            artifact_key,
            exc,
            exc_info=True,
        )
        queue.fail(ticket.ticket_id, str(exc), retry=False)
        return {"artifact_key": artifact_key, "error": str(exc)}


def run_consumer(
    queue: Any,
    *,
    repo_dir: Path | str,
    max_tickets: int = 1,
    run_fn: RunFn | None = None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Drain up to ``max_tickets`` PROMPT_OPTIMIZE tickets; return their outcomes."""
    outcomes: list[dict[str, Any]] = []
    for _ in range(max_tickets):
        outcome = claim_and_run(queue, repo_dir=repo_dir, run_fn=run_fn, today=today)
        if outcome is None:
            break
        outcomes.append(outcome)
    return outcomes


__all__ = ["KIND", "claim_and_run", "enqueue_optimization", "run_consumer"]

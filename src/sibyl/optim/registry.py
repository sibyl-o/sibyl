"""Persistence for optimization runs — lineage + audit trail.

Each run writes a full record to ``data/prompt_optim/<run_id>.json`` (atomic
``.tmp`` → rename, mirroring ``models.registry`` / the kill-switch packet writer)
and appends a one-line summary to ``data/prompt_optim/runs.jsonl`` for the ops
dashboard. This parallels ``data/kill_switch_investigations/`` and keeps prompt-
optimization lineage out of the domain-model ``models/registry.json``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_BASE_DIR = Path("data/prompt_optim")


@dataclass(frozen=True)
class CandidateRecord:
    """One candidate's summary in the persisted lineage."""

    candidate_id: str
    parent_id: str | None
    generation: int
    reward: float | None
    diff_size: int | None


@dataclass(frozen=True)
class OptimizationRun:
    """The full, persisted record of one optimization run."""

    run_id: str
    artifact_key: str
    started_at: str
    baseline_reward: float | None
    winner_reward: float | None
    winner_holdout_reward: float | None
    winner_candidate_id: str
    n_candidates: int
    n_generations: int
    diff_size: int
    gate_report: dict[str, Any]
    pr_url: str | None
    eval_set_hash: str
    mutator_model: str
    bypass_flags: list[str] = field(default_factory=list)
    lineage: list[CandidateRecord] = field(default_factory=list)


def active_bypass_flags() -> list[str]:
    """Names of any ``SIBYL_OPTIM_BYPASS_*`` env flags currently set (audit trail)."""
    out = []
    for key, val in os.environ.items():
        if key.startswith("SIBYL_OPTIM_BYPASS_") and val.strip().lower() in ("1", "true", "yes"):
            out.append(key)
    return sorted(out)


def new_run_id(artifact_key: str) -> str:
    """A unique, sortable-ish run id (timestamp + short uuid)."""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{artifact_key}-{stamp}-{uuid.uuid4().hex[:6]}"


def record_run(run: OptimizationRun, *, base_dir: Path | str = DEFAULT_BASE_DIR) -> Path:
    """Persist ``run`` to ``<base_dir>/<run_id>.json`` and append to ``runs.jsonl``.

    Returns the path to the per-run JSON. Atomic write via ``.tmp`` → ``replace``.
    """
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    path = base / f"{run.run_id}.json"
    tmp = path.with_suffix(".json.tmp")
    payload = asdict(run)
    tmp.write_text(json.dumps(payload, indent=2, default=str))
    tmp.replace(path)

    summary = {
        "run_id": run.run_id,
        "artifact_key": run.artifact_key,
        "started_at": run.started_at,
        "baseline_reward": run.baseline_reward,
        "winner_reward": run.winner_reward,
        "winner_holdout_reward": run.winner_holdout_reward,
        "gate_passed": run.gate_report.get("passed"),
        "first_failure": run.gate_report.get("first_failure"),
        "pr_url": run.pr_url,
    }
    try:
        with (base / "runs.jsonl").open("a") as fh:
            fh.write(json.dumps(summary, default=str) + "\n")
    except OSError:
        logger.warning("record_run: could not append runs.jsonl", exc_info=True)
    return path


__all__ = [
    "CandidateRecord",
    "OptimizationRun",
    "active_bypass_flags",
    "new_run_id",
    "record_run",
]

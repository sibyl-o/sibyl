"""Open a human-review draft PR for an accepted prompt optimization.

Composes :func:`sibyl.optim.pr_writer.draft_pr_from_diff` with an optimization-
specific branch name, commit message, and PR body (reward table + gate report +
lineage + provenance + a loud "human review required" banner). Draft only — the
optimizer never auto-merges; promotion happens through the normal review + retrain
path after a human merges.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import date
from pathlib import Path

from sibyl.optim.artifact import Artifact
from sibyl.optim.candidate import Candidate, Lineage
from sibyl.optim.gates import GateReport
from sibyl.optim.pr_writer import PRResult, draft_pr_from_diff

SubprocessRunner = Callable[..., "subprocess.CompletedProcess[str]"]

_BANNER = (
    "> ⚠️ **HUMAN REVIEW REQUIRED — draft, never auto-merged.** This PR was "
    "produced by the prompt optimizer (`sibyl optimize`). The prompt change passed "
    "the offline gate stack below, but a human must read the prompt diff, sanity-"
    "check the reward, and merge manually. Promotion to production happens through "
    "the normal review + retrain path."
)


def _pct(baseline: float | None, winner: float | None) -> str:
    if baseline is None or winner is None or baseline == 0:
        return "n/a"
    return f"{(winner - baseline) / abs(baseline) * 100:+.1f}%"


def _reward_table(baseline: float | None, dev: float | None, holdout: float | None) -> str:
    def fmt(x: float | None) -> str:
        return "n/a" if x is None else f"{x:.6f}"

    return (
        "| metric | baseline (seed) | winner |\n"
        "|---|---|---|\n"
        f"| dev reward | {fmt(baseline)} | {fmt(dev)} |\n"
        f"| holdout reward | {fmt(baseline)} | {fmt(holdout)} ({_pct(baseline, holdout)}) |\n"
    )


def _gate_table(report: GateReport) -> str:
    rows = ["| gate | passed | reason |", "|---|---|---|"]
    for d in report.decisions:
        rows.append(f"| {d.name} | {'✅' if d.passed else '❌'} | {d.reason} |")
    return "\n".join(rows)


def _lineage_summary(lineage: Lineage) -> str:
    by_gen: dict[int, float] = {}
    for c in lineage.candidates:
        if c.reward is None:
            continue
        by_gen[c.generation] = max(by_gen.get(c.generation, float("-inf")), c.reward)
    parts = [f"gen{g}={by_gen[g]:.6f}" for g in sorted(by_gen)]
    return (
        f"{len(lineage.candidates)} candidates across {len(by_gen)} generations; "
        f"best-per-gen: {', '.join(parts)}"
    )


def build_pr_body(
    *,
    artifact: Artifact,
    winner: Candidate,
    lineage: Lineage,
    gate_report: GateReport,
    baseline_reward: float | None,
    mutator_model: str,
    eval_set_hash: str,
) -> str:
    changed = sorted(k for k in winner.value)
    return "\n\n".join(
        [
            _BANNER,
            f"## Optimized artifact: `{getattr(artifact, 'key', '?')}`",
            "### Reward\n" + _reward_table(baseline_reward, winner.reward, winner.holdout_reward),
            "### Gate report\n" + _gate_table(gate_report),
            "### Diff\n"
            f"- file: `{Path(artifact.file_path).name}`\n"
            f"- optimizable constants: {', '.join(changed)}\n"
            f"- diff size: {winner.diff_size} changed lines",
            "### Lineage\n" + _lineage_summary(lineage),
            "### Provenance\n"
            f"- mutator model: `{mutator_model}`\n"
            f"- eval-set hash: `{eval_set_hash}`\n"
            f"- winner candidate: `{winner.candidate_id}`",
        ]
    )


def open_optimization_pr(
    *,
    artifact: Artifact,
    winner: Candidate,
    lineage: Lineage,
    gate_report: GateReport,
    baseline_reward: float | None,
    repo_dir: Path | str,
    mutator_model: str = "",
    eval_set_hash: str = "",
    today: date | None = None,
    subprocess_runner: SubprocessRunner = subprocess.run,
) -> PRResult:
    """Open a draft PR with the winner's diff. Requires a passing gate report."""
    if not gate_report.passed:
        raise ValueError("open_optimization_pr called with a failing gate report")

    diff = artifact.render_diff(winner.value)
    if not diff:
        raise ValueError("winner produces an empty diff — nothing to open a PR for")

    day = (today or date.today()).isoformat()
    key = getattr(artifact, "key", "artifact")
    branch = f"claude/optimize-{key}-{day}"
    holdout = winner.holdout_reward
    commit_message = (
        f"optimize {key}: holdout reward {baseline_reward} -> {holdout} "
        f"({_pct(baseline_reward, holdout)})\n\n"
        f"Prompt optimization via sibyl optimize. Passed the offline gate stack; "
        f"human review required before merge."
    )
    pr_title = f"optimize {key}: prompt tune ({_pct(baseline_reward, holdout)} holdout)"
    pr_body = build_pr_body(
        artifact=artifact,
        winner=winner,
        lineage=lineage,
        gate_report=gate_report,
        baseline_reward=baseline_reward,
        mutator_model=mutator_model,
        eval_set_hash=eval_set_hash,
    )
    return draft_pr_from_diff(
        repo_dir=repo_dir,
        diff=diff,
        branch=branch,
        commit_message=commit_message,
        pr_title=pr_title,
        pr_body=pr_body,
        subprocess_runner=subprocess_runner,
    )


__all__ = ["build_pr_body", "open_optimization_pr"]

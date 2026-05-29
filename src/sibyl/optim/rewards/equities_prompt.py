"""Reward bundle + eval-panel builder for the Claude equity-analyst prompt.

Fitness = Rank IC of ``overall_conviction`` vs forward returns over a frozen
historical panel (replayed from ``data/equities/{filings,news,prices}``). The full
implementation lands in Phase 4; this module is the registry's wiring target.
"""

from __future__ import annotations

from pathlib import Path

from sibyl.optim.rewards import RewardBundle


def build_reward(*, repo_dir: Path | str) -> RewardBundle:  # noqa: ARG001 — wired in Phase 4
    raise NotImplementedError(
        "equities_analysis_prompts reward bundle lands in Phase 4 "
        "(eval-panel replay + Rank IC of overall_conviction)."
    )


def build_panel(*, repo_dir: Path | str) -> Path:  # noqa: ARG001 — wired in Phase 4
    raise NotImplementedError("equities_analysis_prompts eval-panel builder lands in Phase 4.")


__all__ = ["build_panel", "build_reward"]

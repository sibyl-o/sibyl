"""Unit tests for the optimization PR step (body + guards)."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.optim.candidate import Candidate, Lineage
from sibyl.optim.gates import GateDecision, GateReport
from sibyl.optim.pr_step import build_pr_body, open_optimization_pr


class _Art:
    key = "equities_analysis_prompts"
    file_path = Path("src/sibyl/domains/equities/analysis_prompts.py")
    test_paths = ()

    def __init__(self, diff="diff --git a/x b/x\n+changed\n"):
        self._diff = diff

    def render_diff(self, value):
        return self._diff

    def render_new_text(self, value):
        return "x"

    def read(self):
        return {"P": "x"}

    def version_symbol(self):
        return "PROMPT_VERSION"


def _winner() -> Candidate:
    return Candidate(
        candidate_id="g2-i0-abc",
        parent_id="g1-i0-xyz",
        generation=2,
        value={"EQUITY_ANALYSIS_SYSTEM_PROMPT": "improved"},
        reward=0.13,
        holdout_reward=0.125,
        diff_size=6,
    )


def _lineage(winner: Candidate) -> Lineage:
    seed = Candidate("g0-i0-s", None, 0, {"P": "seed"}, reward=0.10, diff_size=0)
    return Lineage(
        seed_id=seed.candidate_id, candidates=(seed, winner), best_id=winner.candidate_id
    )


def _passing_report() -> GateReport:
    decisions = (
        GateDecision("diff_size", True, "passed"),
        GateDecision("semantic_preservation", True, "passed"),
        GateDecision("fitness", True, "passed"),
        GateDecision("run_tests... ", True, "passed"),
    )
    return GateReport(True, decisions, None)


def test_build_pr_body_has_all_sections():
    w = _winner()
    body = build_pr_body(
        artifact=_Art(),
        winner=w,
        lineage=_lineage(w),
        gate_report=_passing_report(),
        baseline_reward=0.10,
        mutator_model="claude-haiku-4-5-20251001",
        eval_set_hash="abcd1234",
    )
    assert "HUMAN REVIEW REQUIRED" in body
    assert "Reward" in body and "holdout reward" in body
    assert "Gate report" in body
    assert "diff_size" in body
    assert "Lineage" in body
    assert "abcd1234" in body  # provenance
    assert "+25.0%" in body or "+25" in body  # (0.125-0.10)/0.10


def test_open_pr_raises_on_failing_gate():
    w = _winner()
    bad = GateReport(
        False, (GateDecision("fitness", False, "insufficient_improvement"),), "fitness"
    )
    with pytest.raises(ValueError, match="failing gate report"):
        open_optimization_pr(
            artifact=_Art(),
            winner=w,
            lineage=_lineage(w),
            gate_report=bad,
            baseline_reward=0.10,
            repo_dir=".",
        )


def test_open_pr_raises_on_empty_diff():
    w = _winner()
    with pytest.raises(ValueError, match="empty diff"):
        open_optimization_pr(
            artifact=_Art(diff=""),
            winner=w,
            lineage=_lineage(w),
            gate_report=_passing_report(),
            baseline_reward=0.10,
            repo_dir=".",
        )

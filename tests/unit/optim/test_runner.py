"""End-to-end test of the optimization orchestrator.

Uses a real tmp git repo containing a copy of the real analysis_prompts.py, a fake
RewardBundle (rewards a 'MAGIC'-tagged mutation), a fake mutator, and a combined
fake subprocess runner (real git, stubbed push/gh/pytest). Proves the full
evolve → holdout → gate → draft-PR → record path.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.loop import OptimizeBudget
from sibyl.optim.mutator import ReflectiveMutator
from sibyl.optim.rewards import RewardBundle, build_artifact
from sibyl.optim.runner import run_optimization

REPO_ROOT = Path(__file__).resolve().parents[3]
PROMPTS_REL = "src/sibyl/domains/equities/analysis_prompts.py"
PROMPTS_SRC = REPO_ROOT / PROMPTS_REL

_IMPROVED_SYS = (
    "You are a senior equity research analyst. Be precise, skeptical of management "
    "spin, and alert to channel stuffing and aggressive revenue recognition. MAGIC. "
    "Always respond with ONLY valid JSON. No markdown, no code fences."
)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    dest = r / PROMPTS_REL
    dest.parent.mkdir(parents=True)
    dest.write_text(PROMPTS_SRC.read_text())
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=r, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=r, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=r, check=True)
    subprocess.run(["git", "add", "-A"], cwd=r, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=r, check=True)
    return r


def _fake_runner(calls: list[list[str]]):
    def run(cmd, **kwargs):
        argv = list(cmd)
        calls.append(argv)
        if argv[:2] == ["git", "push"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if argv[0] == "git":
            return subprocess.run(cmd, **kwargs)
        if argv[0] == "gh":
            return subprocess.CompletedProcess(cmd, 0, "https://example/pr/9\n", "")
        if any("pytest" in str(a) for a in argv):
            return subprocess.CompletedProcess(cmd, 0, "1 passed", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return run


def _magic_reward() -> RewardBundle:
    def score(value, items):
        has = "MAGIC" in value.get("EQUITY_ANALYSIS_SYSTEM_PROMPT", "")
        r = 0.20 if has else 0.10
        return ScoreResult(reward=r, traces=(Trace("i0", ok=has, score=r),))

    return RewardBundle(
        score_fn=score,
        eval_items=["d1"],
        holdout_items=["d2"],
        smoke_eval_fn=lambda v: StructuralReport(n_total=3, n_ok=3),
    )


def _magic_mutator() -> ReflectiveMutator:
    payload = json.dumps({"EQUITY_ANALYSIS_SYSTEM_PROMPT": _IMPROVED_SYS})
    return ReflectiveMutator(llm_fn=lambda s, u, t: payload, temperature=0.5)


def test_full_run_opens_pr_and_records(repo):
    calls: list[list[str]] = []
    art = build_artifact("equities_analysis_prompts", repo_dir=repo)
    result = run_optimization(
        artifact=art,
        reward=_magic_reward(),
        repo_dir=repo,
        budget=OptimizeBudget(max_generations=2, population_size=2, max_candidates=10),
        mutator=_magic_mutator(),
        subprocess_runner=_fake_runner(calls),
        today=date(2026, 5, 29),
        open_pr=True,
    )

    # Found the MAGIC mutation, holdout improved.
    assert "MAGIC" in result.winner.value["EQUITY_ANALYSIS_SYSTEM_PROMPT"]
    assert result.baseline_reward == 0.10
    assert result.holdout_reward == 0.20
    assert result.gate_report.passed
    assert result.pr_url == "https://example/pr/9"

    # A draft PR was opened on the optimize branch with a sensible title.
    gh_create = [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    assert len(gh_create) == 1
    argv = gh_create[0]
    assert "--draft" in argv
    assert any("optimize equities_analysis_prompts" in a for a in argv)
    assert any("claude/optimize-equities_analysis_prompts-2026-05-29" in a for a in argv)

    # Run persisted.
    run_json = repo / "data" / "prompt_optim" / f"{result.run.run_id}.json"
    assert run_json.exists()
    assert json.loads(run_json.read_text())["pr_url"] == "https://example/pr/9"

    # Working tree restored to the original prompt (HEAD restored + test-gate restore).
    assert (repo / PROMPTS_REL).read_text() == PROMPTS_SRC.read_text()


def test_no_improvement_opens_no_pr_but_records(repo):
    calls: list[list[str]] = []
    # Mutator that never improves (returns nothing parseable).
    flat_mutator = ReflectiveMutator(llm_fn=lambda s, u, t: "not json")
    art = build_artifact("equities_analysis_prompts", repo_dir=repo)
    result = run_optimization(
        artifact=art,
        reward=_magic_reward(),
        repo_dir=repo,
        budget=OptimizeBudget(max_generations=2, population_size=2, early_stop_patience=1),
        mutator=flat_mutator,
        subprocess_runner=_fake_runner(calls),
        today=date(2026, 5, 29),
        open_pr=True,
    )
    # Winner is the seed → empty diff → diff_size gate fails → no PR.
    assert result.pr_url is None
    assert not result.gate_report.passed
    assert result.gate_report.first_failure == "diff_size"
    assert not [c for c in calls if c[:3] == ["gh", "pr", "create"]]
    # But the run was still recorded.
    assert (repo / "data" / "prompt_optim" / f"{result.run.run_id}.json").exists()


def test_no_open_pr_flag_skips_pr(repo):
    calls: list[list[str]] = []
    art = build_artifact("equities_analysis_prompts", repo_dir=repo)
    result = run_optimization(
        artifact=art,
        reward=_magic_reward(),
        repo_dir=repo,
        budget=OptimizeBudget(max_generations=1, population_size=1),
        mutator=_magic_mutator(),
        subprocess_runner=_fake_runner(calls),
        open_pr=False,
    )
    assert result.gate_report.passed
    assert result.pr_url is None
    assert not [c for c in calls if c[:3] == ["gh", "pr", "create"]]

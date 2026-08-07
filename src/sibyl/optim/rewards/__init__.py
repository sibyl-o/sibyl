"""Reward layer — the harness↔reward seam.

The harness (loop/gates/pr) is artifact-agnostic. Everything artifact-specific —
the fitness signal, the eval panel, the schema-validity smoke check — lives behind
:func:`get_reward`, which returns a :class:`RewardBundle`. Adding a new optimizable
artifact is: register an :class:`ArtifactSpec` here + implement one ``build_reward``.

``ArtifactSpec`` describes *where* the optimizable text lives (file + constant
names + guarding tests); :func:`build_artifact` turns a spec into a
:class:`~sibyl.optim.artifact.StringConstantsArtifact`. The per-artifact reward
builders are wired in their own phases (equities first).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sibyl.optim.artifact import StringConstantsArtifact
from sibyl.optim.evaluator import ScoreFn
from sibyl.optim.gates import StructuralReport


@dataclass(frozen=True)
class RewardBundle:
    """Everything the harness needs to score one artifact.

    * ``score_fn(value, items)`` → ``ScoreResult`` — the fitness signal (Rank IC
      for the analyst). Inner-loop, cheap.
    * ``eval_items`` / ``holdout_items`` — frozen, date-split eval panels.
    * ``smoke_eval_fn(value)`` → ``StructuralReport`` — schema-validity on a tiny
      subset, for the semantic-preservation gate.
    """

    score_fn: ScoreFn
    eval_items: Sequence[Any]
    holdout_items: Sequence[Any]
    smoke_eval_fn: Callable[[dict[str, str]], StructuralReport]


@dataclass(frozen=True)
class ArtifactSpec:
    """Static description of an optimizable prompt artifact."""

    key: str
    description: str
    file_rel: str
    symbols: tuple[str, ...]
    version_symbol: str | None = None
    test_paths: tuple[str, ...] = field(default_factory=tuple)
    reward_status: str = "ready"  # "ready" | "phase5" | "phase6" | "phase7"


# The artifact registry. Specs are added in their respective build phases so each
# phase stays self-consistent (a spec's constants must already exist in the file).
ARTIFACT_SPECS: dict[str, ArtifactSpec] = {
    "equities_analysis_prompts": ArtifactSpec(
        key="equities_analysis_prompts",
        description="Claude equity-analyst prompts — filing/news/composite field "
        "specs + system prompt; reward = Rank IC of overall_conviction.",
        file_rel="src/sibyl/domains/equities/analysis_prompts.py",
        symbols=(
            "EQUITY_ANALYSIS_SYSTEM_PROMPT",
            "_FILING_FIELDS",
            "_NEWS_FIELDS",
            "_COMPOSITE_FIELDS",
        ),
        version_symbol="PROMPT_VERSION",
        test_paths=("tests/unit/domains/equities/test_analysis_prompts.py",),
        reward_status="ready",
    ),
    "fed_statement_prompt": ArtifactSpec(
        key="fed_statement_prompt",
        description="FOMC Fed-statement analyzer prompt (instruction + output spec); "
        "reward = Spearman of hawkish_score vs realized signed outcome (small-N).",
        file_rel="src/sibyl/domains/economics/llm/fed_statement_analyzer.py",
        symbols=("FED_INSTRUCTION", "FED_OUTPUT_SPEC"),
        version_symbol=None,
        test_paths=("tests/unit/domains/economics/llm/test_fed_statement_analyzer.py",),
        reward_status="ready",
    ),
    "explain_prompt": ArtifactSpec(
        key="explain_prompt",
        description="Settlement-loss root-cause prompt (explain_consumer.PROMPT_TEMPLATE); "
        "reward = LLM-judge rubric (no direct quantitative signal — the Hermes mode).",
        file_rel="src/sibyl/research/explain_consumer.py",
        symbols=("PROMPT_TEMPLATE",),
        version_symbol=None,
        test_paths=("tests/unit/research/test_explain_prompt_contract.py",),
        reward_status="ready",
    ),
    "sec_scout_prompt": ArtifactSpec(
        key="sec_scout_prompt",
        description="SEC-scout materiality prompt (SYSTEM_PROMPT + FILING_PROMPT_TEMPLATE); "
        "reward = event-study Spearman of signed conviction vs post-filing return. "
        "Panel build needs a filing-body fetcher (bodies are not persisted).",
        file_rel="src/sibyl/research/sec_scout.py",
        symbols=("SYSTEM_PROMPT", "FILING_PROMPT_TEMPLATE"),
        version_symbol=None,
        test_paths=("tests/unit/research/test_sec_scout_prompt_contract.py",),
        reward_status="ready",
    ),
    # Stage B: the flywheel's own meta-prompts. No direct quantitative outcome —
    # LLM-judge rubrics replaying the REAL compose path, guarded by the
    # placeholder mutation gate (rewards/_mutation_gate.py) before any scoring.
    "ksi_investigation_prompt": ArtifactSpec(
        key="ksi_investigation_prompt",
        description="Kill-switch-investigator prompt (INVESTIGATION_PROMPT_TEMPLATE + "
        "PLAYBOOK_SECTION_TEMPLATE); reward = LLM-judge on 4-section structure, "
        "evidence-cited root cause, diff minimality; hard-zero for auto-clear/disable-gate.",
        file_rel="src/sibyl/learning/kill_switch_investigator.py",
        symbols=("INVESTIGATION_PROMPT_TEMPLATE", "PLAYBOOK_SECTION_TEMPLATE"),
        version_symbol=None,
        test_paths=("tests/unit/optim/rewards/test_ksi_prompt.py",),
        reward_status="ready",
    ),
    "playbook_distill_prompt": ArtifactSpec(
        key="playbook_distill_prompt",
        description="Playbook-distillation prompt (scripts/playbook_synthesis.py "
        "DISTILL_PROMPT_TEMPLATE); reward = LLM-judge on diagnose→fix→verify steps, "
        "concreteness, signature-fit, non-contradiction of the reference playbook.",
        file_rel="scripts/playbook_synthesis.py",
        symbols=("DISTILL_PROMPT_TEMPLATE",),
        version_symbol=None,
        test_paths=("tests/unit/optim/rewards/test_playbook_distill_prompt.py",),
        reward_status="ready",
    ),
}


def list_artifacts() -> list[tuple[str, str]]:
    """Return ``(key, description)`` for every registered artifact."""
    return [(s.key, s.description) for s in ARTIFACT_SPECS.values()]


def get_spec(artifact_key: str) -> ArtifactSpec:
    try:
        return ARTIFACT_SPECS[artifact_key]
    except KeyError:
        known = ", ".join(ARTIFACT_SPECS) or "(none)"
        raise KeyError(f"unknown artifact {artifact_key!r}; known: {known}") from None


def build_artifact(artifact_key: str, *, repo_dir: Path | str) -> StringConstantsArtifact:
    """Construct the :class:`StringConstantsArtifact` for ``artifact_key``."""
    spec = get_spec(artifact_key)
    repo_dir = Path(repo_dir)
    return StringConstantsArtifact(
        key=spec.key,
        file_path=repo_dir / spec.file_rel,
        repo_dir=repo_dir,
        symbols=spec.symbols,
        test_paths=spec.test_paths,
        version_symbol=spec.version_symbol,
    )


def get_reward(artifact_key: str, *, repo_dir: Path | str) -> RewardBundle:
    """Build the :class:`RewardBundle` for ``artifact_key``.

    Per-artifact reward builders are wired in their build phases; until then this
    raises ``NotImplementedError`` with the phase that will land it.
    """
    spec = get_spec(artifact_key)
    if artifact_key == "equities_analysis_prompts":
        from sibyl.optim.rewards.equities_prompt import build_reward

        return build_reward(repo_dir=repo_dir)
    if artifact_key == "fed_statement_prompt":
        from sibyl.optim.rewards.fed_statement_prompt import build_reward as _fed_reward

        return _fed_reward(repo_dir=repo_dir)
    if artifact_key == "explain_prompt":
        from sibyl.optim.rewards.explain_prompt import build_reward as _explain_reward

        return _explain_reward(repo_dir=repo_dir)
    if artifact_key == "sec_scout_prompt":
        from sibyl.optim.rewards.sec_scout_prompt import build_reward as _sec_reward

        return _sec_reward(repo_dir=repo_dir)
    if artifact_key == "ksi_investigation_prompt":
        from sibyl.optim.rewards.ksi_prompt import build_reward as _ksi_reward

        return _ksi_reward(repo_dir=repo_dir)
    if artifact_key == "playbook_distill_prompt":
        from sibyl.optim.rewards.playbook_distill_prompt import build_reward as _distill_reward

        return _distill_reward(repo_dir=repo_dir)
    raise NotImplementedError(
        f"reward bundle for {artifact_key!r} is not wired yet (planned: {spec.reward_status})"
    )


def build_panel(artifact_key: str, *, repo_dir: Path | str) -> Path:
    """Assemble and freeze the eval panel for ``artifact_key``; return its path."""
    spec = get_spec(artifact_key)
    if artifact_key == "equities_analysis_prompts":
        from sibyl.optim.rewards.equities_prompt import build_panel as _build

        return _build(repo_dir=repo_dir)
    if artifact_key == "fed_statement_prompt":
        from sibyl.optim.rewards.fed_statement_prompt import build_panel as _fed_build

        return _fed_build(repo_dir=repo_dir)
    if artifact_key == "explain_prompt":
        from sibyl.optim.rewards.explain_prompt import build_panel as _explain_build

        return _explain_build(repo_dir=repo_dir)
    if artifact_key == "sec_scout_prompt":
        from sibyl.optim.rewards.sec_scout_prompt import build_panel as _sec_build

        # SEC bodies aren't persisted → build_panel fetches them via the default
        # rate-limited EDGAR fetcher (make_edgar_fetch_fn) — real network at build time.
        return _sec_build(repo_dir=repo_dir)
    if artifact_key == "ksi_investigation_prompt":
        from sibyl.optim.rewards.ksi_prompt import build_panel as _ksi_build

        return _ksi_build(repo_dir=repo_dir)
    if artifact_key == "playbook_distill_prompt":
        from sibyl.optim.rewards.playbook_distill_prompt import build_panel as _distill_build

        return _distill_build(repo_dir=repo_dir)
    raise NotImplementedError(
        f"eval-panel builder for {artifact_key!r} is not wired yet (planned: {spec.reward_status})"
    )


__all__ = [
    "ARTIFACT_SPECS",
    "ArtifactSpec",
    "RewardBundle",
    "build_artifact",
    "build_panel",
    "get_reward",
    "get_spec",
    "list_artifacts",
]

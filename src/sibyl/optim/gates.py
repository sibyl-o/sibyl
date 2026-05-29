"""The hard gate stack — the Hermes "constraint gates", in Sibyl's fail-closed idiom.

Each gate returns a ``GateDecision(passed, reason, detail)`` (mirroring
``trading.hedging.hedger_gate``), is **fail-closed** (any error → ``passed=False``),
and has a per-gate env bypass (``SIBYL_OPTIM_BYPASS_<NAME>``); a master
``SIBYL_OPTIM_BYPASS_ALL_GATES`` short-circuits everything for offline experiments.

The stack (cheapest-first, short-circuit on first failure):

1. ``diff_size_gate``           — bound the mutation (added lines / total chars).
2. ``semantic_preservation_gate`` — the artifact still yields schema-valid output.
3. ``fitness_gate``             — held-out reward beats baseline by ≥ threshold
                                  (+ optional PBO/DSR overfitting guard).
4. ``run_tests_gate``           — the artifact's declared tests still pass 100%
                                  (last because it is the slowest).

``GateReport.passed`` is the hard precondition for opening any PR.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.optim.artifact import Artifact

logger = logging.getLogger(__name__)

# Defaults (overridable per call).
DEFAULT_MAX_ADDED_LINES = 80
DEFAULT_MAX_TOTAL_CHARS = 6000
DEFAULT_MIN_IMPROVEMENT = 0.02  # +2% relative holdout reward over baseline
DEFAULT_MIN_SEMANTIC_PASS = 1.0  # every smoke item must stay schema-valid
DEFAULT_TESTS_TIMEOUT_S = 900

SubprocessRunner = Callable[..., "subprocess.CompletedProcess[str]"]


def _bypassed(name: str) -> bool:
    """True if this gate (or all gates) is bypassed via env flag."""
    if _flag("SIBYL_OPTIM_BYPASS_ALL_GATES"):
        return True
    return _flag(f"SIBYL_OPTIM_BYPASS_{name.upper()}")


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class GateDecision:
    """Outcome of a single gate."""

    name: str
    passed: bool
    reason: str
    detail: dict[str, Any] = field(default_factory=dict)
    checked_at: str = ""


@dataclass(frozen=True)
class GateReport:
    """Aggregate of a gate-stack run."""

    passed: bool
    decisions: tuple[GateDecision, ...]
    first_failure: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "first_failure": self.first_failure,
            "decisions": [
                {"name": d.name, "passed": d.passed, "reason": d.reason, "detail": d.detail}
                for d in self.decisions
            ],
        }


@dataclass(frozen=True)
class StructuralReport:
    """Result of running an artifact on a smoke subset for schema-validity.

    ``failures`` carries per-item reasons (parse error / out-of-range field) for
    the gate's detail and for the mutator's next reflection.
    """

    n_total: int
    n_ok: int
    failures: tuple[dict[str, Any], ...] = ()

    @property
    def pass_fraction(self) -> float:
        return (self.n_ok / self.n_total) if self.n_total else 0.0


def _relative_delta(baseline: float, candidate: float) -> float:
    """Relative change candidate-vs-baseline; guards division by zero.

    Mirrors ``autopilot.promotion_gate._relative_delta`` so the fitness gate reads
    the same way as the model-promotion gate.
    """
    if baseline == 0.0:
        return 1.0 if candidate > 0 else (-1.0 if candidate < 0 else 0.0)
    return (candidate - baseline) / abs(baseline)


# ── individual gates ───────────────────────────────────────────────────


def diff_size_gate(
    diff: str,
    *,
    max_added_lines: int = DEFAULT_MAX_ADDED_LINES,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
) -> GateDecision:
    """Reject mutations that are too large to review confidently."""
    name = "diff_size"
    if _bypassed(name):
        return GateDecision(name, True, "bypassed", {}, _now())
    added = sum(1 for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
    chars = len(diff)
    detail = {"added_lines": added, "total_chars": chars, "max_added_lines": max_added_lines}
    if not diff.strip():
        return GateDecision(name, False, "empty_diff", detail, _now())
    if added > max_added_lines:
        return GateDecision(name, False, "too_many_added_lines", detail, _now())
    if chars > max_total_chars:
        return GateDecision(name, False, "too_many_chars", detail, _now())
    return GateDecision(name, True, "passed", detail, _now())


def semantic_preservation_gate(
    value: dict[str, str],
    *,
    smoke_eval_fn: Callable[[dict[str, str]], StructuralReport],
    min_pass_fraction: float = DEFAULT_MIN_SEMANTIC_PASS,
) -> GateDecision:
    """The mutated artifact must still produce schema-valid output on a smoke set."""
    name = "semantic_preservation"
    if _bypassed(name):
        return GateDecision(name, True, "bypassed", {}, _now())
    try:
        report = smoke_eval_fn(value)
    except Exception as exc:  # noqa: BLE001 — fail-closed
        logger.warning("semantic_preservation_gate: smoke_eval_fn raised: %s", exc, exc_info=True)
        return GateDecision(name, False, "smoke_eval_raised", {"error": str(exc)}, _now())
    detail = {
        "n_total": report.n_total,
        "n_ok": report.n_ok,
        "pass_fraction": round(report.pass_fraction, 4),
        "failures": list(report.failures)[:5],
    }
    if report.n_total == 0:
        return GateDecision(name, False, "no_smoke_items", detail, _now())
    if report.pass_fraction < min_pass_fraction:
        return GateDecision(name, False, "schema_regression", detail, _now())
    return GateDecision(name, True, "passed", detail, _now())


def fitness_gate(
    *,
    baseline_reward: float,
    holdout_reward: float,
    min_improvement: float = DEFAULT_MIN_IMPROVEMENT,
    overfit_metrics: dict[str, Any] | None = None,
) -> GateDecision:
    """Held-out reward must beat baseline by ≥ ``min_improvement`` (relative).

    When ``overfit_metrics`` carries CPCV fold sharpes and/or DSR inputs, the
    autopilot overfitting gate (PBO < 0.5, DSR ≥ 0.5) must also pass — guarding
    against a winner that is merely the luckiest of N trials.
    """
    name = "fitness"
    if _bypassed(name):
        return GateDecision(name, True, "bypassed", {}, _now())
    delta = _relative_delta(baseline_reward, holdout_reward)
    detail: dict[str, Any] = {
        "baseline_reward": baseline_reward,
        "holdout_reward": holdout_reward,
        "relative_delta": round(delta, 4),
        "min_improvement": min_improvement,
    }
    if delta < min_improvement:
        return GateDecision(name, False, "insufficient_improvement", detail, _now())

    if overfit_metrics:
        try:
            from sibyl.autopilot.overfitting_gate import check_overfitting

            decision = check_overfitting(cand_metrics=overfit_metrics)
            detail["overfit"] = {
                "pbo": decision.pbo,
                "dsr": decision.dsr,
                "reason": decision.reason,
            }
            if not decision.pass_:
                return GateDecision(name, False, f"overfit:{decision.reason}", detail, _now())
        except Exception as exc:  # noqa: BLE001 — fail-closed
            logger.warning("fitness_gate: overfitting check raised: %s", exc, exc_info=True)
            return GateDecision(name, False, "overfit_check_raised", detail, _now())

    return GateDecision(name, True, "passed", detail, _now())


def run_tests_gate(
    artifact: Artifact,
    value: dict[str, str],
    *,
    repo_dir: Path | str,
    subprocess_runner: SubprocessRunner = subprocess.run,
    pytest_command: Sequence[str] | None = None,
    timeout_s: int = DEFAULT_TESTS_TIMEOUT_S,
) -> GateDecision:
    """The artifact's declared tests must pass 100% against the mutated file.

    Materializes the mutated file content, runs the declared ``test_paths``, and
    *always* restores the original content (crash-safe ``finally``). The mutated
    write is in-place on the artifact's file; the gate is meant to run on an
    optimization branch where transient working-tree mutation is acceptable.
    """
    name = "tests_pass"
    if _bypassed(name):
        return GateDecision(name, True, "bypassed", {}, _now())

    test_paths = list(artifact.test_paths)
    if not test_paths:
        return GateDecision(name, False, "no_test_paths_declared", {}, _now())

    file_path = Path(artifact.file_path)
    cmd = list(pytest_command or [sys.executable, "-m", "pytest", "-o", "addopts=", "-q"])
    cmd = [*cmd, *test_paths]
    detail: dict[str, Any] = {"test_paths": test_paths, "cmd": cmd}

    original = file_path.read_text()
    try:
        file_path.write_text(artifact.render_new_text(value))
        try:
            proc = subprocess_runner(
                cmd,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.warning("run_tests_gate: pytest unavailable/timeout: %s", exc)
            return GateDecision(name, False, "pytest_unavailable", detail, _now())
        detail["returncode"] = proc.returncode
        detail["stdout_tail"] = (proc.stdout or "")[-500:]
        if proc.returncode != 0:
            return GateDecision(name, False, "tests_failed", detail, _now())
        return GateDecision(name, True, "passed", detail, _now())
    finally:
        file_path.write_text(original)


# ── orchestration ──────────────────────────────────────────────────────


def run_gate_stack(
    *,
    artifact: Artifact,
    value: dict[str, str],
    diff: str,
    baseline_reward: float,
    holdout_reward: float,
    smoke_eval_fn: Callable[[dict[str, str]], StructuralReport],
    repo_dir: Path | str,
    subprocess_runner: SubprocessRunner = subprocess.run,
    max_added_lines: int = DEFAULT_MAX_ADDED_LINES,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
    min_improvement: float = DEFAULT_MIN_IMPROVEMENT,
    min_semantic_pass: float = DEFAULT_MIN_SEMANTIC_PASS,
    overfit_metrics: dict[str, Any] | None = None,
    pytest_command: Sequence[str] | None = None,
    run_tests: bool = True,
) -> GateReport:
    """Run the gate stack cheapest-first, short-circuiting on the first failure.

    The cheap gates run before the expensive pytest gate, so a too-large or
    low-fitness candidate is rejected without paying for a test run.
    """
    decisions: list[GateDecision] = []

    def _record(decision: GateDecision) -> bool:
        decisions.append(decision)
        return decision.passed

    if not _record(
        diff_size_gate(diff, max_added_lines=max_added_lines, max_total_chars=max_total_chars)
    ):
        return GateReport(False, tuple(decisions), decisions[-1].name)

    if not _record(
        semantic_preservation_gate(
            value, smoke_eval_fn=smoke_eval_fn, min_pass_fraction=min_semantic_pass
        )
    ):
        return GateReport(False, tuple(decisions), decisions[-1].name)

    if not _record(
        fitness_gate(
            baseline_reward=baseline_reward,
            holdout_reward=holdout_reward,
            min_improvement=min_improvement,
            overfit_metrics=overfit_metrics,
        )
    ):
        return GateReport(False, tuple(decisions), decisions[-1].name)

    if run_tests and not _record(
        run_tests_gate(
            artifact,
            value,
            repo_dir=repo_dir,
            subprocess_runner=subprocess_runner,
            pytest_command=pytest_command,
        )
    ):
        return GateReport(False, tuple(decisions), decisions[-1].name)

    return GateReport(True, tuple(decisions), None)


__all__ = [
    "GateDecision",
    "GateReport",
    "StructuralReport",
    "diff_size_gate",
    "fitness_gate",
    "run_gate_stack",
    "run_tests_gate",
    "semantic_preservation_gate",
]

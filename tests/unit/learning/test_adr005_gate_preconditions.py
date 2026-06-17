"""AD-11: focused coverage of the ADR-005 §5 precondition gate.

Pins the DL-expert boundary on :func:`evaluate_adr005_preconditions` (≥5 pass,
<5 hold) and verifies that the two callers that own the operator escape hatch
(``rl_deploy_gate`` / ``hedger_gate``) honor their bypass env vars. The shared
precondition function itself reads no env — bypass lives in the callers — so the
bypass cases drive the gates that actually consult it.
"""

from __future__ import annotations

import pytest

from sibyl.execution.rl_deploy_gate import (
    env_bypass_set as exec_bypass_set,
)
from sibyl.execution.rl_deploy_gate import (
    evaluate_execution_deploy_gate,
)
from sibyl.learning.adr005_gate import (
    DEFAULT_MIN_DL_EXPERTS,
    Adr005PreconditionResult,
    evaluate_adr005_preconditions,
)
from sibyl.trading.hedging.hedger_gate import (
    env_bypass_set as hedger_bypass_set,
)
from sibyl.trading.hedging.hedger_gate import (
    evaluate_hedger_deploy_gate,
)

# Settlement signal that comfortably clears precondition 2 so the DL-expert
# count is the only thing that can hold the gate.
_RICH_SETTLEMENT = (500, 5)


# --- DL-expert boundary on the shared precondition -------------------------


# Passing diversity stub (v1.2 §5) so the count/threshold boundary tests isolate
# THEIR precondition; the diversity behavior is covered in test_adr005_diversity.py.
def _diverse() -> tuple[bool, float | None, int]:
    return (True, 0.4, 5)


@pytest.mark.parametrize("dl_experts", [5, 6, 12])
def test_passes_at_or_above_min_dl_experts(dl_experts: int) -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: dl_experts,
        settlement_stats_fn=lambda: _RICH_SETTLEMENT,
        diversity_fn=_diverse,
    )
    assert r.passed is True
    assert r.reason is None
    assert r.detail["dl_experts"] == dl_experts
    assert r.detail["min_dl_experts"] == DEFAULT_MIN_DL_EXPERTS


@pytest.mark.parametrize("dl_experts", [0, 1, 4])
def test_holds_below_min_dl_experts(dl_experts: int) -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: dl_experts,
        settlement_stats_fn=lambda: _RICH_SETTLEMENT,
    )
    assert r.passed is False
    assert r.reason == "insufficient_dl_experts"
    assert r.detail["dl_experts"] == dl_experts


def test_dl_expert_count_checked_before_settlement() -> None:
    # Both preconditions failing → DL-expert shortfall is reported first.
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: (0, 0),
    )
    assert r.passed is False
    assert r.reason == "insufficient_dl_experts"


def test_min_dl_experts_override_respected() -> None:
    # A custom threshold shifts the boundary: 3 experts pass when min is 3.
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 3,
        settlement_stats_fn=lambda: _RICH_SETTLEMENT,
        min_dl_experts=3,
        diversity_fn=_diverse,
    )
    assert r.passed is True
    assert r.detail["min_dl_experts"] == 3


# --- Bypass env honored (callers that own the escape hatch) ----------------


@pytest.mark.parametrize("truthy", ["1", "true", "TRUE", "yes", " Yes "])
def test_exec_bypass_env_truthy_values(monkeypatch: pytest.MonkeyPatch, truthy: str) -> None:
    monkeypatch.setenv("SIBYL_RL_EXECUTION_BYPASS_GATE", truthy)
    assert exec_bypass_set() is True


@pytest.mark.parametrize("falsy", ["", "0", "false", "no", "off"])
def test_exec_bypass_env_falsy_values(monkeypatch: pytest.MonkeyPatch, falsy: str) -> None:
    monkeypatch.setenv("SIBYL_RL_EXECUTION_BYPASS_GATE", falsy)
    assert exec_bypass_set() is False


def test_exec_gate_bypassed_despite_failing_preconditions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIBYL_RL_EXECUTION_BYPASS_GATE", "1")
    # Everything that could hold the gate is failing, yet bypass forces pass.
    decision = evaluate_execution_deploy_gate(
        corpus_ready=False,
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: (0, 0),
    )
    assert decision.passed is True
    assert decision.reason == "bypassed"
    assert decision.detail == {"bypass": True}


def test_exec_gate_holds_without_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIBYL_RL_EXECUTION_BYPASS_GATE", raising=False)
    decision = evaluate_execution_deploy_gate(
        corpus_ready=True,
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: _RICH_SETTLEMENT,
    )
    assert decision.passed is False
    assert decision.reason == "insufficient_dl_experts"


@pytest.mark.parametrize("truthy", ["1", "true", "Yes"])
def test_hedger_bypass_env_truthy_values(monkeypatch: pytest.MonkeyPatch, truthy: str) -> None:
    monkeypatch.setenv("SIBYL_DEEP_HEDGER_BYPASS_GATE", truthy)
    assert hedger_bypass_set() is True


def test_hedger_gate_bypassed_despite_failing_preconditions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SIBYL_DEEP_HEDGER_BYPASS_GATE", "1")
    decision = evaluate_hedger_deploy_gate(
        eval_report=None,  # no eval would otherwise hold the gate
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: (0, 0),
    )
    assert decision.passed is True
    assert decision.reason == "bypassed"


def test_hedger_gate_holds_without_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SIBYL_DEEP_HEDGER_BYPASS_GATE", raising=False)
    decision = evaluate_hedger_deploy_gate(
        eval_report={
            "nn_cvar_95": 1.0,
            "analytical_cvar_95": 2.0,
            "improvement_pct": 50.0,
        },
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: _RICH_SETTLEMENT,
    )
    assert decision.passed is False
    assert decision.reason == "insufficient_dl_experts"


# --- Result shape ----------------------------------------------------------


def test_result_is_frozen() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 5, settlement_stats_fn=lambda: _RICH_SETTLEMENT
    )
    assert isinstance(r, Adr005PreconditionResult)
    with pytest.raises(Exception):
        r.passed = False  # type: ignore[misc]

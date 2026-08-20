"""Tests for the ADR-005 §5 deep-hedger deploy gate."""

from __future__ import annotations

import json

import pytest

from sibyl.trading.hedging.hedger_gate import (
    count_dl_experts,
    evaluate_hedger_deploy_gate,
)

# An eval report where the NN beats analytical (precondition 3 satisfied).
_GOOD_EVAL = {
    "nn_cvar_95": 800.0,
    "analytical_cvar_95": 1000.0,
    "improvement_pct": 20.0,
}
# NN worse than analytical.
_BAD_EVAL = {
    "nn_cvar_95": 1100.0,
    "analytical_cvar_95": 1000.0,
    "improvement_pct": -10.0,
}


def _experts(n: int):
    return lambda: n


def _settlement(ticks: int, domains: int):
    return lambda: (ticks, domains)


# Passing diversity stub (v1.2 §5 precondition) so tests that reach §5 with a good
# eval can isolate the count/settlement/margin behavior they assert. The diversity
# behavior itself is covered in tests/unit/learning/test_adr005_diversity.py.
def _diverse():
    return (True, 0.4, 5)


def test_holds_with_zero_dl_experts() -> None:
    # The production-today case: eval passes, settlement rich, but 0 DL experts.
    decision = evaluate_hedger_deploy_gate(
        eval_report=_GOOD_EVAL,
        dl_expert_count_fn=_experts(0),
        settlement_stats_fn=_settlement(500, 5),
    )
    assert decision.passed is False
    assert decision.reason == "insufficient_dl_experts"


def test_holds_when_nn_loses_to_analytical() -> None:
    decision = evaluate_hedger_deploy_gate(
        eval_report=_BAD_EVAL,
        dl_expert_count_fn=_experts(10),
        settlement_stats_fn=_settlement(500, 5),
    )
    assert decision.passed is False
    assert decision.reason == "below_eval_margin"


def test_holds_on_nan_eval() -> None:
    # A corrupted training run can emit NaN CVaR/improvement. NaN is a float, so it
    # slips an isinstance check, and NaN<margin / NaN>NaN are both False — without an
    # explicit finiteness guard the gate would fall through to a PASS. Must HOLD.
    nan = float("nan")
    decision = evaluate_hedger_deploy_gate(
        eval_report={"nn_cvar_95": nan, "analytical_cvar_95": nan, "improvement_pct": nan},
        dl_expert_count_fn=_experts(5),
        settlement_stats_fn=_settlement(200, 5),
        diversity_fn=_diverse,
    )
    assert decision.passed is False
    assert decision.reason == "below_eval_margin"


def test_holds_on_inf_improvement() -> None:
    decision = evaluate_hedger_deploy_gate(
        eval_report={"nn_cvar_95": 1.0, "analytical_cvar_95": 2.0, "improvement_pct": float("inf")},
        dl_expert_count_fn=_experts(5),
        settlement_stats_fn=_settlement(200, 5),
        diversity_fn=_diverse,
    )
    assert decision.passed is False
    assert decision.reason == "below_eval_margin"


def test_holds_on_none_improvement() -> None:
    # The cycle stamps improvement_pct=None when the eval is degenerate/invalid
    # (Task 2). The gate must treat None as below-margin, not crash or pass.
    decision = evaluate_hedger_deploy_gate(
        eval_report={"nn_cvar_95": 1.0, "analytical_cvar_95": 2.0, "improvement_pct": None},
        dl_expert_count_fn=_experts(5),
        settlement_stats_fn=_settlement(200, 5),
        diversity_fn=_diverse,
    )
    assert decision.passed is False
    assert decision.reason == "below_eval_margin"


def test_holds_with_no_eval() -> None:
    decision = evaluate_hedger_deploy_gate(
        eval_report=None,
        dl_expert_count_fn=_experts(10),
        settlement_stats_fn=_settlement(500, 5),
    )
    assert decision.passed is False
    assert decision.reason == "no_eval"


def test_holds_with_thin_settlement_signal() -> None:
    decision = evaluate_hedger_deploy_gate(
        eval_report=_GOOD_EVAL,
        dl_expert_count_fn=_experts(10),
        settlement_stats_fn=_settlement(50, 1),
        diversity_fn=_diverse,
    )
    assert decision.passed is False
    assert decision.reason == "insufficient_settlement_signal"


def test_passes_when_all_preconditions_met() -> None:
    decision = evaluate_hedger_deploy_gate(
        eval_report=_GOOD_EVAL,
        dl_expert_count_fn=_experts(5),
        settlement_stats_fn=_settlement(100, 3),
        diversity_fn=_diverse,
    )
    assert decision.passed is True
    assert decision.reason == "passed"


def test_bypass_flag(monkeypatch) -> None:
    monkeypatch.setenv("SIBYL_DEEP_HEDGER_BYPASS_GATE", "1")
    decision = evaluate_hedger_deploy_gate(
        eval_report=None,
        dl_expert_count_fn=_experts(0),
        settlement_stats_fn=_settlement(0, 0),
    )
    assert decision.passed is True
    assert decision.reason == "bypassed"


def test_default_settlement_fn_is_fail_closed(monkeypatch) -> None:
    # No settlement fn injected → default is settlement_stats_from_events.
    # On a machine where PG is reachable and has settlement data that fn can
    # return non-zero, so monkeypatch it to simulate the DB-unreachable path
    # (which is what "fail-closed" means: no signal → gate holds).
    monkeypatch.setattr(
        "sibyl.learning.adr005_gate.settlement_stats_from_events",
        lambda: (0, 0),
    )
    decision = evaluate_hedger_deploy_gate(
        eval_report=_GOOD_EVAL,
        dl_expert_count_fn=_experts(10),
        diversity_fn=_diverse,
    )
    assert decision.passed is False
    assert decision.reason == "insufficient_settlement_signal"


def test_count_dl_experts_reads_tags(tmp_path, monkeypatch) -> None:
    # Force JSON backend so SIBYL_REGISTRY_BACKEND=pg (the gmk default) doesn't
    # route count_dl_experts to the live PG db and return its real dl_expert count
    # rather than the 2-entry fixture below.
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    registry = {
        "a": {"tags": ["dl_expert", "crypto"]},
        "b": {"tags": ["baseline"]},
        "c": {"tags": ["dl_expert"]},
    }
    path = tmp_path / "registry.json"
    path.write_text(json.dumps(registry))
    assert count_dl_experts(path) == 2


def test_count_dl_experts_missing_file_is_zero(tmp_path, monkeypatch) -> None:
    # Force JSON backend — see test_count_dl_experts_reads_tags for rationale.
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    assert count_dl_experts(tmp_path / "nope.json") == 0


@pytest.mark.parametrize("improvement", [0.0, 0.01])
def test_zero_margin_threshold_accepts_break_even(improvement) -> None:
    report = {
        "nn_cvar_95": 1000.0,
        "analytical_cvar_95": 1000.0,
        "improvement_pct": improvement,
    }
    decision = evaluate_hedger_deploy_gate(
        eval_report=report,
        dl_expert_count_fn=_experts(5),
        settlement_stats_fn=_settlement(100, 3),
        diversity_fn=_diverse,
    )
    assert decision.passed is True

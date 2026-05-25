"""Tests for the RL execution-agent deploy gate (shared ADR-005 §5)."""

from __future__ import annotations

from sibyl.execution.rl_deploy_gate import evaluate_execution_deploy_gate


def test_holds_when_corpus_not_ready() -> None:
    d = evaluate_execution_deploy_gate(
        corpus_ready=False,
        dl_expert_count_fn=lambda: 10,
        settlement_stats_fn=lambda: (500, 5),
    )
    assert d.passed is False
    assert d.reason == "corpus_not_ready"


def test_holds_when_dl_experts_short() -> None:
    d = evaluate_execution_deploy_gate(
        corpus_ready=True,
        dl_expert_count_fn=lambda: 0,
        settlement_stats_fn=lambda: (500, 5),
    )
    assert d.passed is False
    assert d.reason == "insufficient_dl_experts"


def test_passes_when_all_met() -> None:
    d = evaluate_execution_deploy_gate(
        corpus_ready=True,
        dl_expert_count_fn=lambda: 5,
        settlement_stats_fn=lambda: (100, 3),
    )
    assert d.passed is True
    assert d.reason == "passed"


def test_bypass(monkeypatch) -> None:
    monkeypatch.setenv("SIBYL_RL_EXECUTION_BYPASS_GATE", "1")
    d = evaluate_execution_deploy_gate(corpus_ready=False, dl_expert_count_fn=lambda: 0)
    assert d.passed is True
    assert d.reason == "bypassed"

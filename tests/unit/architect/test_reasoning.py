"""Tests for the LLM reasoning engine."""

import pytest

from sibyl.architect.knowledge_graph import KnowledgeGraph
from sibyl.architect.reasoning import ReasoningEngine, _build_snapshot_summary
from sibyl.architect.state_collector import DomainSnapshot, SystemSnapshot


@pytest.fixture
def kg():
    g = KnowledgeGraph(db_path=":memory:")
    yield g
    g.close()


def _make_snapshot(**domain_kwargs):
    domains = {}
    for name, kwargs in domain_kwargs.items():
        domains[name] = DomainSnapshot(domain=name, **kwargs)
    return SystemSnapshot(
        timestamp="2026-03-12T10:00:00+00:00",
        domains=domains,
    )


class TestBuildSnapshotSummary:
    def test_empty_snapshot(self):
        snap = SystemSnapshot()
        summary = _build_snapshot_summary(snap)
        assert summary == ""

    def test_with_domains(self):
        snap = _make_snapshot(
            crypto={"equity_cents": 105_000, "trade_count": 20, "win_rate": 0.6},
        )
        summary = _build_snapshot_summary(snap)
        assert "crypto" in summary
        assert "$1050" in summary
        assert "60.0%" in summary

    def test_with_budget(self):
        snap = _make_snapshot(crypto={"trade_count": 1})
        snap.llm_budget = {"total_spend": 3.50}
        summary = _build_snapshot_summary(snap)
        assert "$3.50" in summary

    def test_legacy_flat_model_metrics(self):
        snap = SystemSnapshot(model_registry=[{"accuracy": 0.61, "auc": 0.68}])
        assert "acc=0.61 auc=0.68" in _build_snapshot_summary(snap)

    def test_nested_model_metrics_override_legacy_values(self):
        snap = SystemSnapshot(
            model_registry=[
                {"accuracy": 0.61, "auc": 0.68, "metrics": {"accuracy": 0.0, "auc": 0.72}}
            ]
        )
        assert "acc=0.0 auc=0.72" in _build_snapshot_summary(snap)

    def test_truncation(self):
        snap = _make_snapshot(
            **{f"domain_{i}": {"equity_cents": 100_000, "trade_count": i} for i in range(50)}
        )
        summary = _build_snapshot_summary(snap)
        assert len(summary) <= 3000


class TestReasoningEngineHeuristic:
    """Test heuristic fallback (no LLM/anthropic)."""

    def test_heuristic_no_issues(self):
        engine = ReasoningEngine()
        snap = _make_snapshot(
            crypto={"equity_cents": 105_000, "drawdown_pct": 0.02},
        )
        result = engine._heuristic_analysis(snap, {})
        assert result["llm_used"] is False
        assert "normally" in result["summary"]

    def test_heuristic_high_drawdown(self):
        engine = ReasoningEngine()
        snap = _make_snapshot(
            crypto={"equity_cents": 85_000, "drawdown_pct": 0.15},
        )
        result = engine._heuristic_analysis(snap, {})
        assert len(result["actions"]) >= 1
        assert result["actions"][0]["type"] == "escalate"

    def test_heuristic_kill_switch(self):
        engine = ReasoningEngine()
        snap = _make_snapshot(
            crypto={"drawdown_pct": 0.01, "kill_switch": True},
        )
        result = engine._heuristic_analysis(snap, {})
        assert any(a["type"] == "escalate" for a in result["actions"])

    def test_heuristic_correlated_pairs(self):
        engine = ReasoningEngine()
        snap = _make_snapshot(crypto={"trade_count": 10})
        cross = {"correlated_pairs": [["crypto", "economics", 0.75]]}
        result = engine._heuristic_analysis(snap, cross)
        assert any(a["type"] == "rebalance" for a in result["actions"])

    def test_heuristic_with_risk_flags(self):
        engine = ReasoningEngine()
        snap = _make_snapshot(crypto={"trade_count": 10})
        cross = {"risk_flags": ["flag1", "flag2"]}
        result = engine._heuristic_analysis(snap, cross)
        assert "risk flags" in result["summary"]


class TestReasoningEngineReason:
    """Test the reason() dispatch (always falls back to heuristic in tests)."""

    def test_reason_tier1_fallback(self, kg):
        engine = ReasoningEngine()  # No API key → heuristic
        snap = _make_snapshot(crypto={"trade_count": 10})
        result = engine.reason(snap, {}, kg, tier=1)
        assert result["llm_used"] is False

    def test_reason_tier3_fallback(self, kg):
        engine = ReasoningEngine()
        snap = _make_snapshot(crypto={"trade_count": 10})
        result = engine.reason(snap, {}, kg, tier=3)
        assert result["llm_used"] is False

    def test_reason_with_concern(self, kg):
        engine = ReasoningEngine()
        snap = _make_snapshot(crypto={"trade_count": 10, "drawdown_pct": 0.12})
        result = engine.reason(snap, {}, kg, concern="Why is crypto drawing down?")
        assert result["llm_used"] is False

    def test_reason_manual(self, kg):
        engine = ReasoningEngine()
        snap = _make_snapshot(crypto={"trade_count": 10})
        result = engine.reason_manual("explain portfolio state", snap, kg)
        assert "summary" in result

    def test_budget_exhausted_fallback(self, kg):
        """When budget refuses, should use heuristic."""
        budget_mock = type("B", (), {"can_spend": lambda self, x: False})()
        engine = ReasoningEngine(budget=budget_mock)
        snap = _make_snapshot(crypto={"trade_count": 10})
        result = engine.reason(snap, {}, kg, tier=1)
        assert result["llm_used"] is False

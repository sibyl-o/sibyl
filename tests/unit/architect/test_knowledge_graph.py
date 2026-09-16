"""Tests for the DuckDB knowledge graph."""

import pytest

from sibyl.architect.knowledge_graph import _HAS_DUCKDB, KnowledgeGraph
from sibyl.architect.state_collector import DomainSnapshot, SystemSnapshot


@pytest.fixture
def kg():
    """In-memory DuckDB knowledge graph."""
    g = KnowledgeGraph(db_path=":memory:")
    yield g
    g.close()


@pytest.fixture
def sample_snapshot():
    """A snapshot with 3 domains.  Use a recent timestamp so time-windowed
    queries (e.g. domain_trend(days=30)) don't break as real time advances."""
    from datetime import UTC, datetime, timedelta

    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    return SystemSnapshot(
        timestamp=recent,
        domains={
            "crypto": DomainSnapshot(
                domain="crypto",
                equity_cents=105_000,
                drawdown_pct=0.03,
                trade_count=50,
                win_rate=0.62,
                n_positions=3,
            ),
            "nfl": DomainSnapshot(
                domain="nfl",
                equity_cents=98_000,
                drawdown_pct=0.08,
                trade_count=20,
                win_rate=0.55,
                n_positions=0,
            ),
            "economics": DomainSnapshot(
                domain="economics",
                equity_cents=101_000,
                drawdown_pct=0.01,
                trade_count=15,
                win_rate=0.67,
                n_positions=1,
            ),
        },
    )


@pytest.mark.skipif(not _HAS_DUCKDB, reason="duckdb not installed")
class TestKnowledgeGraph:
    def test_ingest_snapshot(self, kg, sample_snapshot):
        rows = kg.ingest_snapshot(sample_snapshot)
        assert rows == 3
        assert kg.snapshot_count() == 3

    def test_ingest_multiple_snapshots(self, kg, sample_snapshot):
        kg.ingest_snapshot(sample_snapshot)
        kg.ingest_snapshot(sample_snapshot)
        assert kg.snapshot_count() == 6

    def test_log_decision(self, kg):
        did = kg.log_decision(
            category="retrain",
            domain="crypto",
            reasoning="accuracy dropped below threshold",
            action_taken="queued retrain",
            confidence=0.8,
        )
        assert len(did) == 12
        assert kg.decision_count() == 1

    def test_log_decision_with_llm(self, kg):
        kg.log_decision(
            category="analysis",
            domain="nfl",
            reasoning="LLM analysis",
            llm_used=True,
            llm_model="claude-haiku-4-5-20251001",
            llm_cost_usd=0.002,
            action_taken="escalate",
            confidence=0.6,
        )
        assert kg.decision_count() == 1

    def test_recent_decisions(self, kg):
        for i in range(5):
            kg.log_decision(
                category=f"cat_{i}",
                domain="crypto",
                action_taken=f"action_{i}",
            )
        decisions = kg.recent_decisions(limit=3)
        assert len(decisions) == 3
        # Most recent first
        assert decisions[0]["category"] == "cat_4"

    def test_log_intervention(self, kg):
        iid = kg.log_intervention(
            domain="crypto",
            trigger="emergency_drawdown",
            action="pause",
            details={"drawdown_pct": 0.16},
            pre_metrics={"equity_cents": 84000},
        )
        assert len(iid) == 12

    def test_intervention_track_record(self, kg):
        # Need to log and update outcomes
        iid = kg.log_intervention(
            domain="crypto",
            trigger="refit_accuracy",
            action="retrain",
        )
        # Update outcome
        kg._conn.execute(
            "UPDATE interventions SET outcome = 'improved' WHERE intervention_id = ?",
            [iid],
        )
        record = kg.intervention_track_record()
        assert "refit_accuracy" in record
        assert record["refit_accuracy"]["improved"] == 1

    def test_log_cross_domain_corr(self, kg):
        kg.log_cross_domain_corr("crypto", "nfl", pnl_corr=0.45)
        corrs = kg.cross_correlations()
        assert len(corrs) == 1
        assert corrs[0]["domain_a"] == "crypto"
        assert corrs[0]["domain_b"] == "nfl"
        assert corrs[0]["pnl_correlation"] == pytest.approx(0.45)

    def test_legacy_equity_level_correlations_do_not_mix_with_return_evidence(self, kg):
        kg._conn.execute(
            "CREATE TABLE IF NOT EXISTS cross_domain_corr "
            "(ts TIMESTAMP, domain_a VARCHAR, domain_b VARCHAR, pnl_correlation DOUBLE, "
            "signal_correlation DOUBLE, regime_alignment DOUBLE)"
        )
        kg._conn.execute(
            "INSERT INTO cross_domain_corr VALUES (NOW(), 'nfl', 'mlb', 1.0, 0.0, 1.0)"
        )
        kg.log_cross_domain_corr("nfl", "mlb", pnl_corr=-1.0)
        row = kg.cross_correlations()[0]
        assert row["pnl_correlation"] == -1.0
        assert row["regime_alignment"] is None
        assert row["basis"] == "matched_interval_nav_returns_v1"

    def test_domain_trend(self, kg, sample_snapshot):
        kg.ingest_snapshot(sample_snapshot)
        trend = kg.domain_trend("crypto", days=30)
        assert len(trend) == 1
        assert trend[0]["equity_cents"] == 105_000

    def test_domain_trend_empty(self, kg):
        trend = kg.domain_trend("nonexistent", days=7)
        assert trend == []

    def test_close_and_reopen(self, tmp_path):
        db_path = str(tmp_path / "test.duckdb")
        kg1 = KnowledgeGraph(db_path=db_path)
        kg1.log_decision(category="test", action_taken="test")
        kg1.close()

        kg2 = KnowledgeGraph(db_path=db_path)
        assert kg2.decision_count() == 1
        kg2.close()

    def test_empty_snapshot_count(self, kg):
        assert kg.snapshot_count() == 0

    def test_context_snapshot_json(self, kg):
        """Verify context dict is stored as JSON."""
        kg.log_decision(
            category="test",
            context={"key": "value", "nested": {"a": 1}},
        )
        decisions = kg.recent_decisions(limit=1)
        assert len(decisions) == 1


class TestKnowledgeGraphNoDuckDB:
    """Test graceful degradation without DuckDB."""

    def test_no_duckdb_returns_empty(self):
        """If _conn is None, all queries return empty."""
        kg = KnowledgeGraph.__new__(KnowledgeGraph)
        kg._conn = None
        kg._db_path = ":memory:"

        assert kg.ingest_snapshot(SystemSnapshot()) == 0
        assert kg.domain_trend("crypto") == []
        assert kg.recent_decisions() == []
        assert kg.intervention_track_record() == {}
        assert kg.cross_correlations() == []
        assert kg.snapshot_count() == 0
        assert kg.decision_count() == 0

        # Log methods should not raise
        kg.log_decision(category="test")
        kg.log_intervention(domain="test", trigger="t", action="a")
        kg.log_cross_domain_corr("a", "b", 0.5)
        kg.close()  # Should not raise

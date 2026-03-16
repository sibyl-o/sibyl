"""Tests for the feedback loop."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from sibyl.architect.feedback import _CONFOUNDER_WEIGHTS, FeedbackLoop
from sibyl.architect.knowledge_graph import KnowledgeGraph

_has_duckdb = pytest.importorskip("duckdb") is not None


@pytest.fixture
def kg():
    g = KnowledgeGraph(db_path=":memory:")
    yield g
    g.close()


@pytest.fixture
def feedback():
    return FeedbackLoop(
        confounder_window_days=7,
        causal_confidence_threshold=0.5,
    )


class TestConfounderDetection:
    def test_no_confounders(self, kg, feedback):
        now = datetime.now(UTC)
        start = now - timedelta(days=7)
        confounders = feedback._detect_confounders(kg, "crypto", start, now)
        assert confounders == []

    @pytest.mark.skipif(not _has_duckdb, reason="duckdb not installed")
    def test_regime_change_detected(self, kg, feedback):
        now = datetime.now(UTC)
        start = now - timedelta(days=7)
        # Insert oscillating equity series
        for i in range(10):
            equity = 100_000 + (1000 if i % 2 == 0 else -1000)
            ts = (start + timedelta(hours=i * 12)).isoformat()
            kg._conn.execute(
                "INSERT INTO domain_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [ts, "crypto", equity, 0.0, 0, 0.5, 0, False, None, None],
            )
        confounders = feedback._detect_confounders(kg, "crypto", start, now)
        assert any(c["type"] == "regime_change" for c in confounders)

    @pytest.mark.skipif(not _has_duckdb, reason="duckdb not installed")
    def test_multiple_interventions_detected(self, kg, feedback):
        now = datetime.now(UTC)
        start = now - timedelta(days=7)
        # Insert multiple interventions
        for i in range(3):
            ts = (start + timedelta(hours=i * 24)).isoformat()
            kg._conn.execute(
                "INSERT INTO interventions "
                "(ts, intervention_id, domain, trigger, action, outcome) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [ts, f"int_{i}", "crypto", "test", "test", "improved"],
            )
        confounders = feedback._detect_confounders(kg, "crypto", start, now)
        assert any(c["type"] == "multiple_interventions" for c in confounders)


class TestCausalConfidence:
    def test_no_confounders_full_confidence(self, feedback):
        assert feedback._compute_causal_confidence([]) == 1.0

    def test_regime_change_reduces_confidence(self, feedback):
        confounders = [{"type": "regime_change"}]
        conf = feedback._compute_causal_confidence(confounders)
        assert conf == pytest.approx(1.0 - _CONFOUNDER_WEIGHTS["regime_change"])

    def test_multiple_confounders_stack(self, feedback):
        confounders = [
            {"type": "regime_change"},
            {"type": "fomc_event"},
        ]
        conf = feedback._compute_causal_confidence(confounders)
        expected = 1.0 - _CONFOUNDER_WEIGHTS["regime_change"] - _CONFOUNDER_WEIGHTS["fomc_event"]
        assert conf == pytest.approx(expected)

    def test_confidence_floor_at_zero(self, feedback):
        # Many confounders should not go below 0
        confounders = [
            {"type": "regime_change"},
            {"type": "fomc_event"},
            {"type": "vix_spike"},
            {"type": "data_event"},
            {"type": "multiple_interventions"},
        ]
        conf = feedback._compute_causal_confidence(confounders)
        assert conf >= 0.0


class TestOutcomeClassification:
    def test_improved_by_drawdown(self, feedback):
        pre = {"drawdown_pct": 0.10, "win_rate": 0.50}
        post = {"drawdown_pct": 0.05, "win_rate": 0.50}
        assert feedback._classify_outcome(pre, post, 1.0) == "improved"

    def test_improved_by_win_rate(self, feedback):
        pre = {"drawdown_pct": 0.05, "win_rate": 0.50}
        post = {"drawdown_pct": 0.05, "win_rate": 0.55}
        assert feedback._classify_outcome(pre, post, 1.0) == "improved"

    def test_worsened(self, feedback):
        pre = {"drawdown_pct": 0.05, "win_rate": 0.50}
        post = {"drawdown_pct": 0.10, "win_rate": 0.50}
        assert feedback._classify_outcome(pre, post, 1.0) == "worsened"

    def test_neutral(self, feedback):
        pre = {"drawdown_pct": 0.05, "win_rate": 0.50}
        post = {"drawdown_pct": 0.05, "win_rate": 0.50}
        assert feedback._classify_outcome(pre, post, 1.0) == "neutral"

    def test_confounded_low_confidence(self, feedback):
        pre = {"drawdown_pct": 0.10, "win_rate": 0.50}
        post = {"drawdown_pct": 0.05, "win_rate": 0.55}
        # Even though metrics improved, low confidence → confounded
        assert feedback._classify_outcome(pre, post, 0.3) == "confounded"

    def test_threshold_boundary(self, feedback):
        pre = {"drawdown_pct": 0.10}
        post = {"drawdown_pct": 0.05}
        # At exactly the threshold
        assert feedback._classify_outcome(pre, post, 0.5) == "improved"


class TestEvaluatePending:
    def test_no_pending(self, kg, feedback):
        evaluated = feedback.evaluate_pending(kg)
        assert evaluated == 0

    def test_too_recent_not_evaluated(self, kg, feedback):
        kg.log_intervention(
            domain="crypto",
            trigger="refit",
            action="retrain",
            pre_metrics={"drawdown_pct": 0.1, "win_rate": 0.5},
        )
        evaluated = feedback.evaluate_pending(kg)
        assert evaluated == 0  # Too recent

    @pytest.mark.skipif(not _has_duckdb, reason="duckdb not installed")
    def test_old_enough_evaluated(self, kg, feedback):
        old = datetime.now(UTC) - timedelta(days=8)
        # Insert old intervention
        kg._conn.execute(
            "INSERT INTO interventions "
            "(ts, intervention_id, domain, trigger, action, "
            "pre_metrics, outcome) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                old.isoformat(),
                "test_int_1",
                "crypto",
                "refit",
                "retrain",
                json.dumps({"drawdown_pct": 0.1, "win_rate": 0.5}),
                "pending",
            ],
        )
        # Insert a recent snapshot for post-metrics
        kg._conn.execute(
            "INSERT INTO domain_snapshots VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                datetime.now(UTC).isoformat(),
                "crypto",
                105_000,
                0.03,
                50,
                0.6,
                0,
                False,
                None,
                None,
            ],
        )
        evaluated = feedback.evaluate_pending(kg)
        assert evaluated == 1

    def test_null_conn_returns_zero(self, feedback):
        kg_mock = type("KG", (), {"_conn": None})()
        assert feedback.evaluate_pending(kg_mock) == 0


class TestGetTrackRecord:
    def test_empty_track_record(self, kg, feedback):
        record = feedback.get_track_record(kg)
        assert record == {}

    @pytest.mark.skipif(not _has_duckdb, reason="duckdb not installed")
    def test_track_record_aggregation(self, kg, feedback):
        # Insert interventions with known outcomes
        for i, outcome in enumerate(["improved", "improved", "worsened"]):
            kg._conn.execute(
                "INSERT INTO interventions "
                "(ts, intervention_id, domain, trigger, action, outcome, "
                "causal_confidence) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    datetime.now(UTC).isoformat(),
                    f"tr_{i}",
                    "crypto",
                    "refit_accuracy",
                    "retrain",
                    outcome,
                    0.8,
                ],
            )
        record = feedback.get_track_record(kg)
        assert "refit_accuracy" in record
        assert record["refit_accuracy"]["improved"] == 2
        assert record["refit_accuracy"]["worsened"] == 1

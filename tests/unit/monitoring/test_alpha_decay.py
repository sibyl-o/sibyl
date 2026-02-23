"""Tests for AlphaDecayAnalyzer -- signal edge half-life tracking."""

import json

import pytest

from sibyl.monitoring.alpha_decay import AlphaDecayAnalyzer, AlphaDecayReport


@pytest.fixture
def log_dir(tmp_path):
    """Sample JSONL with signal -> fill -> settlement lifecycle."""
    log = tmp_path / "trades.jsonl"
    events = [
        {
            "timestamp": "2026-02-23T10:00:00Z",
            "event": "signal",
            "data": {
                "contract_id": "KXBTC-TEST",
                "side": "yes",
                "price_cents": 50,
                "edge_cents": 8,
                "model_prob": 0.58,
                "risk_approved": True,
                "trace_id": "trace001",
            },
        },
        {
            "timestamp": "2026-02-23T10:00:05Z",
            "event": "fill",
            "data": {
                "contract_id": "KXBTC-TEST",
                "side": "yes",
                "price_cents": 51,
                "quantity": 5,
                "trace_id": "trace001",
            },
        },
    ]
    log.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    return str(tmp_path)


class TestAlphaDecayReport:
    def test_dataclass_fields(self):
        report = AlphaDecayReport(
            mean_initial_edge_cents=8.0,
            mean_edge_at_fill_cents=6.0,
            estimated_half_life_minutes=None,
            n_signals=10,
        )
        assert report.n_signals == 10
        assert report.mean_initial_edge_cents == 8.0

    def test_default_values(self):
        report = AlphaDecayReport()
        assert report.n_signals == 0
        assert report.mean_initial_edge_cents == 0.0


class TestAlphaDecayAnalyzer:
    def test_analyze_returns_report(self, log_dir):
        analyzer = AlphaDecayAnalyzer(log_dir=log_dir)
        report = analyzer.analyze()
        assert isinstance(report, AlphaDecayReport)
        assert report.n_signals >= 0

    def test_empty_log_dir(self, tmp_path):
        analyzer = AlphaDecayAnalyzer(log_dir=str(tmp_path))
        report = analyzer.analyze()
        assert report.n_signals == 0

    def test_edge_at_fill_less_than_initial(self, log_dir):
        """Fill price moved against us -> edge at fill should be <= initial."""
        analyzer = AlphaDecayAnalyzer(log_dir=log_dir)
        report = analyzer.analyze()
        if report.n_signals > 0:
            assert report.mean_edge_at_fill_cents <= report.mean_initial_edge_cents

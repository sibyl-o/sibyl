"""Tests for AdverseSelectionAnalyzer."""

import json

import pandas as pd
import pytest

from sibyl.monitoring.adverse_selection import AdverseSelectionAnalyzer


@pytest.fixture
def log_dir(tmp_path):
    """Create a temp log dir with sample JSONL fill events."""
    log = tmp_path / "trades.jsonl"
    events = [
        {
            "timestamp": "2026-02-23T10:00:00Z",
            "event": "fill",
            "data": {
                "contract_id": "KXBTC-TEST",
                "side": "yes",
                "price_cents": 55,
                "quantity": 10,
                "trace_id": "trace001",
            },
        },
        {
            "timestamp": "2026-02-23T10:05:00Z",
            "event": "equity_snapshot",
            "data": {
                "contract_id": "KXBTC-TEST",
                "mid_price_cents": 52,
            },
        },
        {
            "timestamp": "2026-02-23T10:15:00Z",
            "event": "equity_snapshot",
            "data": {
                "contract_id": "KXBTC-TEST",
                "mid_price_cents": 50,
            },
        },
    ]
    lines = [json.dumps(e) for e in events]
    log.write_text("\n".join(lines) + "\n")
    return str(tmp_path)


class TestAdverseSelectionAnalyzer:
    def test_summary_returns_dict(self, log_dir):
        """Summary should return aggregate statistics."""
        analyzer = AdverseSelectionAnalyzer(log_dir=log_dir)
        summary = analyzer.summary()
        assert isinstance(summary, dict)
        assert "n_fills" in summary
        assert summary["n_fills"] >= 0

    def test_analyze_returns_dataframe(self, log_dir):
        """Analyze should return a DataFrame."""
        analyzer = AdverseSelectionAnalyzer(log_dir=log_dir)
        df = analyzer.analyze()
        assert isinstance(df, pd.DataFrame)

    def test_empty_log_dir(self, tmp_path):
        """Empty log dir should return empty results."""
        analyzer = AdverseSelectionAnalyzer(log_dir=str(tmp_path))
        summary = analyzer.summary()
        assert summary["n_fills"] == 0

    def test_empty_log_dir_analyze(self, tmp_path):
        """Empty log dir should return empty DataFrame."""
        analyzer = AdverseSelectionAnalyzer(log_dir=str(tmp_path))
        df = analyzer.analyze()
        assert isinstance(df, pd.DataFrame)

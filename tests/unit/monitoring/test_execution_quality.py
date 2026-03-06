"""Tests for execution quality dashboard endpoint."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.ops_dashboard import DashboardDataReader


@pytest.fixture
def reader(tmp_path):
    return DashboardDataReader(project_root=tmp_path)


@pytest.fixture
def trade_log(tmp_path):
    """Create a sample trade JSONL file."""
    log_dir = tmp_path / "logs" / "trading"
    log_dir.mkdir(parents=True)
    trades_file = log_dir / "trades.jsonl"

    entries = [
        {"event": "signal", "edge_cents": 15, "timestamp": "2025-03-01T00:01:00Z"},
        {"event": "signal", "edge_cents": 0, "timestamp": "2025-03-01T00:02:00Z"},
        {"event": "signal", "edge_cents": 8, "timestamp": "2025-03-01T00:03:00Z"},
        {"event": "order_placed", "timestamp": "2025-03-01T00:04:00Z"},
        {"event": "order_placed", "timestamp": "2025-03-01T00:05:00Z"},
        {"event": "fill", "edge_cents": 15, "timestamp": "2025-03-01T00:06:00Z"},
        {"event": "risk_blocked", "layer": "vpin", "timestamp": "2025-03-01T00:07:00Z"},
        {"event": "risk_blocked", "layer": "vpin", "timestamp": "2025-03-01T00:08:00Z"},
        {"event": "risk_blocked", "layer": "cvar", "timestamp": "2025-03-01T00:09:00Z"},
    ]
    lines = [json.dumps(e) for e in entries]
    trades_file.write_text("\n".join(lines))
    return trades_file


class TestExecutionQuality:
    """Tests for read_execution_quality()."""

    def test_empty_returns_zeros(self, reader):
        """No trade logs should return zero counts."""
        result = reader.read_execution_quality()
        assert result["signals"] == 0
        assert result["fills"] == 0
        assert result["fill_rate"] == 0.0

    def test_signal_count(self, reader, trade_log):
        """Should count signal events."""
        result = reader.read_execution_quality()
        assert result["signals"] == 3

    def test_order_and_fill_count(self, reader, trade_log):
        """Should count orders and fills."""
        result = reader.read_execution_quality()
        assert result["orders"] == 2
        assert result["fills"] == 1

    def test_fill_rate(self, reader, trade_log):
        """Fill rate = fills / orders."""
        result = reader.read_execution_quality()
        assert result["fill_rate"] == 0.5  # 1 fill / 2 orders

    def test_blocked_count(self, reader, trade_log):
        """Should count risk blocks."""
        result = reader.read_execution_quality()
        assert result["blocked"] == 3

    def test_breaches_by_layer(self, reader, trade_log):
        """Should break down breaches by risk layer."""
        result = reader.read_execution_quality()
        assert result["breaches_by_layer"]["vpin"] == 2
        assert result["breaches_by_layer"]["cvar"] == 1

    def test_edge_distribution(self, reader, trade_log):
        """Should compute edge stats from signal events."""
        result = reader.read_execution_quality()
        dist = result["edge_distribution"]
        assert dist["count"] == 3
        assert dist["min"] == 0
        assert dist["max"] == 15

    def test_zero_edge_pct(self, reader, trade_log):
        """Should report percentage of zero-edge signals."""
        result = reader.read_execution_quality()
        # 1 of 3 signals has edge=0
        assert 30.0 <= result["zero_edge_pct"] <= 34.0

    def test_avg_edge(self, reader, trade_log):
        """Should compute average edge across all signals."""
        result = reader.read_execution_quality()
        # (15 + 0 + 8) / 3 ≈ 7.67
        assert 7.0 <= result["avg_edge_cents"] <= 8.0

    def test_avg_filled_edge(self, reader, trade_log):
        """Should compute average edge of filled orders only."""
        result = reader.read_execution_quality()
        assert result["avg_filled_edge_cents"] == 15.0

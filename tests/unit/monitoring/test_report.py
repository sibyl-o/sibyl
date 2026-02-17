"""Tests for performance reporting module."""

from __future__ import annotations

import json

import pytest

from sibyl.monitoring.report import (
    format_report,
    load_checkpoint,
    load_trade_log,
    summarize,
)


class TestLoadCheckpoint:
    def test_load_checkpoint_valid(self, tmp_path):
        """Valid checkpoint file loads correctly."""
        cp = {
            "initial_equity_cents": 10000,
            "cash_cents": 9500,
            "realized_pnl_cents": 200,
            "unrealized_pnl_cents": -50,
            "day_start_equity_cents": 10000,
            "trade_count": 5,
            "winning_trades": 3,
            "positions": {
                "KXBTC-260215-T100000": {
                    "side": "yes",
                    "quantity": 10,
                    "fills_fifo": [[55, 10]],
                }
            },
        }
        path = tmp_path / "state.json"
        path.write_text(json.dumps(cp))

        result = load_checkpoint(path)
        assert result["initial_equity_cents"] == 10000
        assert result["trade_count"] == 5

    def test_load_checkpoint_missing(self, tmp_path):
        """Missing checkpoint file raises FileNotFoundError."""
        with pytest.raises(FileNotFoundError, match="Checkpoint not found"):
            load_checkpoint(tmp_path / "nonexistent.json")


class TestLoadTradeLog:
    def test_load_trade_log_valid(self, tmp_path):
        """Valid JSONL log loads correctly."""
        log_path = tmp_path / "trades.jsonl"
        entries = [
            {"timestamp": "2026-01-01T00:00:00+00:00", "event": "signal", "data": {}},
            {"timestamp": "2026-01-01T00:01:00+00:00", "event": "fill", "data": {"pnl_cents": 50}},
            {"timestamp": "2026-01-01T00:02:00+00:00", "event": "fill", "data": {"pnl_cents": -30}},
        ]
        log_path.write_text("\n".join(json.dumps(e) for e in entries))

        result = load_trade_log(log_path)
        assert len(result) == 3
        assert result[0]["event"] == "signal"
        assert result[1]["event"] == "fill"

    def test_load_trade_log_empty(self, tmp_path):
        """Empty log file returns empty list."""
        log_path = tmp_path / "trades.jsonl"
        log_path.write_text("")

        result = load_trade_log(log_path)
        assert result == []

    def test_load_trade_log_missing(self, tmp_path):
        """Missing log file returns empty list (not an error)."""
        result = load_trade_log(tmp_path / "missing.jsonl")
        assert result == []

    def test_load_trade_log_last_n(self, tmp_path):
        """last_n parameter limits entries."""
        log_path = tmp_path / "trades.jsonl"
        entries = [
            {"timestamp": f"2026-01-01T00:0{i}:00+00:00", "event": "fill", "data": {}}
            for i in range(5)
        ]
        log_path.write_text("\n".join(json.dumps(e) for e in entries))

        result = load_trade_log(log_path, last_n=2)
        assert len(result) == 2


class TestSummarize:
    def test_summarize_with_fills(self):
        """Summary with checkpoint and fill events."""
        cp = {
            "initial_equity_cents": 10000,
            "cash_cents": 9500,
            "realized_pnl_cents": 200,
            "unrealized_pnl_cents": -50,
            "trade_count": 4,
            "winning_trades": 3,
            "positions": {
                "C1": {"side": "yes", "quantity": 5, "fills_fifo": [[60, 5]]},
            },
        }
        events = [
            {"timestamp": "2026-01-01T00:00:00+00:00", "event": "signal", "data": {}},
            {"timestamp": "2026-01-01T01:00:00+00:00", "event": "fill", "data": {"pnl_cents": 100}},
            {"timestamp": "2026-01-01T02:00:00+00:00", "event": "fill", "data": {"pnl_cents": -40}},
            {"timestamp": "2026-01-01T03:00:00+00:00", "event": "risk_breach", "data": {}},
        ]

        summary = summarize(cp, events)
        assert summary["equity_cents"] == 10000 + 200 + (-50)
        assert summary["return_pct"] == pytest.approx(1.5, abs=0.01)
        assert summary["win_rate"] == pytest.approx(0.75)
        assert summary["open_positions"] == 1
        assert summary["fill_count"] == 2
        assert summary["signal_count"] == 1
        assert summary["risk_breach_count"] == 1
        assert summary["avg_win_cents"] == 100.0
        assert summary["avg_loss_cents"] == -40.0
        assert summary["duration_hours"] == pytest.approx(3.0, abs=0.01)

    def test_summarize_no_trades(self):
        """Summary with no events and no checkpoint."""
        summary = summarize(None, [])
        assert summary["equity_cents"] == 0
        assert summary["return_pct"] == 0.0
        assert summary["trade_count"] == 0
        assert summary["win_rate"] == 0.0
        assert summary["fill_count"] == 0
        assert summary["duration_hours"] == 0.0


class TestFormatReport:
    def test_format_produces_string(self):
        """format_report returns a non-empty string."""
        summary = {
            "equity_cents": 10150,
            "initial_equity_cents": 10000,
            "return_pct": 1.5,
            "realized_pnl_cents": 200,
            "unrealized_pnl_cents": -50,
            "trade_count": 4,
            "winning_trades": 3,
            "win_rate": 0.75,
            "fill_count": 6,
            "signal_count": 10,
            "risk_breach_count": 2,
            "avg_win_cents": 100.0,
            "avg_loss_cents": -40.0,
            "open_positions": 1,
            "position_details": {"C1": {"side": "yes", "quantity": 5}},
            "first_event_time": "2026-01-01T00:00:00",
            "last_event_time": "2026-01-01T03:00:00",
            "duration_hours": 3.0,
        }
        output = format_report(summary)
        assert "Sibyl Paper Trading Report" in output
        assert "$101.50" in output
        assert "+1.50%" in output
        assert "75.0%" in output
        assert "C1" in output

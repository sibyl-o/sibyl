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

    def test_format_with_per_asset(self):
        """format_report renders per-asset P&L section."""
        summary = {
            "equity_cents": 10000,
            "initial_equity_cents": 10000,
            "return_pct": 0.0,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "win_rate": 0.0,
            "fill_count": 0,
            "signal_count": 0,
            "risk_breach_count": 0,
            "avg_win_cents": 0.0,
            "avg_loss_cents": 0.0,
            "open_positions": 0,
            "position_details": {},
            "first_event_time": None,
            "last_event_time": None,
            "duration_hours": 0.0,
            "per_asset": {
                "BTC": {"realized_pnl_cents": 300, "fill_count": 5, "signal_count": 10},
                "ETH": {"realized_pnl_cents": -100, "fill_count": 2, "signal_count": 4},
            },
        }
        output = format_report(summary)
        assert "Per-Asset P&L" in output
        assert "BTC" in output
        assert "ETH" in output

    def test_format_with_daily_pnl(self):
        """format_report renders daily P&L table."""
        summary = {
            "equity_cents": 10000,
            "initial_equity_cents": 10000,
            "return_pct": 0.0,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "win_rate": 0.0,
            "fill_count": 0,
            "signal_count": 0,
            "risk_breach_count": 0,
            "avg_win_cents": 0.0,
            "avg_loss_cents": 0.0,
            "open_positions": 0,
            "position_details": {},
            "first_event_time": None,
            "last_event_time": None,
            "duration_hours": 0.0,
            "daily_pnl": [
                {
                    "date": "2026-01-01",
                    "equity_cents": 10100,
                    "daily_return_pct": 1.0,
                    "cumulative_return_pct": 1.0,
                },
                {
                    "date": "2026-01-02",
                    "equity_cents": 10200,
                    "daily_return_pct": 0.99,
                    "cumulative_return_pct": 1.99,
                },
            ],
        }
        output = format_report(summary)
        assert "Daily P&L" in output
        assert "2026-01-01" in output
        assert "2026-01-02" in output

    def test_format_with_calibration(self):
        """format_report renders calibration section."""
        summary = {
            "equity_cents": 10000,
            "initial_equity_cents": 10000,
            "return_pct": 0.0,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "win_rate": 0.0,
            "fill_count": 0,
            "signal_count": 0,
            "risk_breach_count": 0,
            "avg_win_cents": 0.0,
            "avg_loss_cents": 0.0,
            "open_positions": 0,
            "position_details": {},
            "first_event_time": None,
            "last_event_time": None,
            "duration_hours": 0.0,
            "calibration": {
                "ece": 0.05,
                "total_settlements": 20,
                "buckets": [
                    {"bucket": "60-70%", "count": 10, "mean_predicted": 0.65, "mean_actual": 0.70},
                    {"bucket": "70-80%", "count": 10, "mean_predicted": 0.75, "mean_actual": 0.80},
                ],
            },
        }
        output = format_report(summary)
        assert "Calibration" in output
        assert "ECE" in output
        assert "60-70%" in output
        assert "70-80%" in output

    def test_format_with_risk_stats(self):
        """format_report renders risk filter stats."""
        summary = {
            "equity_cents": 10000,
            "initial_equity_cents": 10000,
            "return_pct": 0.0,
            "realized_pnl_cents": 0,
            "unrealized_pnl_cents": 0,
            "trade_count": 0,
            "winning_trades": 0,
            "win_rate": 0.0,
            "fill_count": 0,
            "signal_count": 0,
            "risk_breach_count": 0,
            "avg_win_cents": 0.0,
            "avg_loss_cents": 0.0,
            "open_positions": 0,
            "position_details": {},
            "first_event_time": None,
            "last_event_time": None,
            "duration_hours": 0.0,
            "risk_stats": {
                "position_limits": 5,
                "cooldown": 3,
            },
        }
        output = format_report(summary)
        assert "Risk Filters" in output
        assert "position_limits" in output
        assert "cooldown" in output
        assert "blocked" in output


# ============================================================
# Private helper functions
# ============================================================


class TestExtractAsset:
    def test_btc_contract(self):
        """BTC contract IDs extracted correctly."""
        from sibyl.monitoring.report import _extract_asset

        assert _extract_asset("KXBTC-260215-T100000") == "BTC"

    def test_eth_contract(self):
        """ETH contract IDs extracted correctly."""
        from sibyl.monitoring.report import _extract_asset

        assert _extract_asset("KXETH-260215-T3000") == "ETH"

    def test_other_contract(self):
        """Non-crypto contracts return OTHER."""
        from sibyl.monitoring.report import _extract_asset

        assert _extract_asset("KXNFL-26-KC") == "OTHER"

    def test_case_insensitive(self):
        """Extraction is case-insensitive."""
        from sibyl.monitoring.report import _extract_asset

        assert _extract_asset("kxbtc-260215-T100000") == "BTC"


class TestComputePerAsset:
    def test_groups_fills_and_signals_by_asset(self):
        """Per-asset stats group fills and signals correctly."""
        from sibyl.monitoring.report import _compute_per_asset

        fills = [
            {"event": "fill", "data": {"contract_id": "KXBTC-260215-T100000", "pnl_cents": 200}},
            {"event": "fill", "data": {"contract_id": "KXBTC-260215-T105000", "pnl_cents": -50}},
            {"event": "fill", "data": {"contract_id": "KXETH-260215-T3000", "pnl_cents": 100}},
        ]
        signals = [
            {"event": "signal", "data": {"contract_id": "KXBTC-260215-T100000"}},
            {"event": "signal", "data": {"contract_id": "KXETH-260215-T3000"}},
            {"event": "signal", "data": {"contract_id": "KXETH-260215-T3500"}},
        ]

        result = _compute_per_asset(fills, signals)
        assert result["BTC"]["fill_count"] == 2
        assert result["BTC"]["realized_pnl_cents"] == 150
        assert result["BTC"]["signal_count"] == 1
        assert result["ETH"]["fill_count"] == 1
        assert result["ETH"]["realized_pnl_cents"] == 100
        assert result["ETH"]["signal_count"] == 2

    def test_empty_input(self):
        """Empty fills and signals return empty dict."""
        from sibyl.monitoring.report import _compute_per_asset

        result = _compute_per_asset([], [])
        assert result == {}


class TestComputeDailyPnl:
    def test_daily_pnl_from_equity_snapshots(self):
        """Daily P&L computed from equity_snapshot events."""
        from sibyl.monitoring.report import _compute_daily_pnl

        events = [
            {
                "event": "equity_snapshot",
                "timestamp": "2026-01-01T10:00:00+00:00",
                "data": {"equity_cents": 10000},
            },
            {
                "event": "equity_snapshot",
                "timestamp": "2026-01-01T22:00:00+00:00",
                "data": {"equity_cents": 10200},
            },
            {
                "event": "equity_snapshot",
                "timestamp": "2026-01-02T10:00:00+00:00",
                "data": {"equity_cents": 10300},
            },
            {
                "event": "equity_snapshot",
                "timestamp": "2026-01-02T22:00:00+00:00",
                "data": {"equity_cents": 10400},
            },
        ]

        result = _compute_daily_pnl(events)
        assert len(result) == 2
        assert result[0]["date"] == "2026-01-01"
        assert result[0]["equity_cents"] == 10200
        assert result[1]["date"] == "2026-01-02"
        assert result[1]["equity_cents"] == 10400

    def test_no_snapshots(self):
        """Empty events return empty list."""
        from sibyl.monitoring.report import _compute_daily_pnl

        result = _compute_daily_pnl([])
        assert result == []

    def test_non_snapshot_events_ignored(self):
        """Non equity_snapshot events are filtered out."""
        from sibyl.monitoring.report import _compute_daily_pnl

        events = [
            {"event": "fill", "timestamp": "2026-01-01T10:00:00+00:00", "data": {}},
            {"event": "signal", "timestamp": "2026-01-01T11:00:00+00:00", "data": {}},
        ]

        result = _compute_daily_pnl(events)
        assert result == []


class TestComputeCalibration:
    def test_calibration_from_settlements(self):
        """Calibration buckets computed from settlement events."""
        from sibyl.monitoring.report import _compute_calibration

        events = [
            {"event": "settlement", "data": {"predicted_prob": 0.65, "outcome_yes": True}},
            {"event": "settlement", "data": {"predicted_prob": 0.62, "outcome_yes": True}},
            {"event": "settlement", "data": {"predicted_prob": 0.68, "outcome_yes": False}},
            {"event": "settlement", "data": {"predicted_prob": 0.75, "outcome_yes": True}},
            {"event": "settlement", "data": {"predicted_prob": 0.78, "outcome_yes": True}},
        ]

        result = _compute_calibration(events)
        assert result is not None
        assert result["total_settlements"] == 5
        assert "ece" in result
        assert "buckets" in result
        # 60-70% bucket: 3 items (0.65, 0.62, 0.68)
        # 70-80% bucket: 2 items (0.75, 0.78)
        bucket_labels = [b["bucket"] for b in result["buckets"]]
        assert "60-70%" in bucket_labels
        assert "70-80%" in bucket_labels

    def test_no_settlements_returns_none(self):
        """No settlement events return None."""
        from sibyl.monitoring.report import _compute_calibration

        result = _compute_calibration([])
        assert result is None

    def test_settlements_without_predicted_prob_returns_none(self):
        """Settlements without predicted_prob are skipped; if all skip, returns None."""
        from sibyl.monitoring.report import _compute_calibration

        events = [
            {"event": "settlement", "data": {"outcome_yes": True}},
            {"event": "settlement", "data": {"outcome_yes": False}},
        ]
        result = _compute_calibration(events)
        assert result is None


class TestComputeRiskStats:
    def test_groups_by_layer(self):
        """Risk breaches grouped by layer."""
        from sibyl.monitoring.report import _compute_risk_stats

        risk_breaches = [
            {
                "event": "risk_breach",
                "data": {
                    "layer": "position_limits",
                    "reason": "limit exceeded",
                },
            },
            {
                "event": "risk_breach",
                "data": {
                    "layer": "position_limits",
                    "reason": "limit exceeded",
                },
            },
            {
                "event": "risk_breach",
                "data": {
                    "layer": "cooldown",
                    "reason": "in cooldown",
                },
            },
            {
                "event": "risk_breach",
                "data": {
                    "layer": "kill_switch",
                    "reason": "triggered",
                },
            },
        ]

        result = _compute_risk_stats(risk_breaches)
        assert result["position_limits"] == 2
        assert result["cooldown"] == 1
        assert result["kill_switch"] == 1

    def test_empty_returns_empty(self):
        """No breaches returns empty dict."""
        from sibyl.monitoring.report import _compute_risk_stats

        result = _compute_risk_stats([])
        assert result == {}


class TestSummarizeEnhanced:
    def test_summarize_includes_per_asset(self):
        """summarize includes per_asset key."""
        events = [
            {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "event": "fill",
                "data": {
                    "contract_id": "KXBTC-260215-T100000",
                    "pnl_cents": 50,
                },
            },
        ]
        summary = summarize(None, events)
        assert "per_asset" in summary
        assert "BTC" in summary["per_asset"]

    def test_summarize_includes_daily_pnl(self):
        """summarize includes daily_pnl key."""
        events = [
            {
                "timestamp": "2026-01-01T10:00:00+00:00",
                "event": "equity_snapshot",
                "data": {"equity_cents": 10000},
            },
        ]
        summary = summarize(None, events)
        assert "daily_pnl" in summary

    def test_summarize_includes_calibration(self):
        """summarize includes calibration key."""
        events = [
            {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "event": "settlement",
                "data": {
                    "predicted_prob": 0.7,
                    "outcome_yes": True,
                },
            },
        ]
        summary = summarize(None, events)
        assert "calibration" in summary
        assert summary["calibration"] is not None

    def test_summarize_includes_risk_stats(self):
        """summarize includes risk_stats key."""
        events = [
            {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "event": "risk_breach",
                "data": {
                    "layer": "cooldown",
                    "reason": "too soon",
                },
            },
        ]
        summary = summarize(None, events)
        assert "risk_stats" in summary
        assert summary["risk_stats"]["cooldown"] == 1

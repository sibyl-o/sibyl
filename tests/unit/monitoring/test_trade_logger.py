"""Tests for structured JSON trade logger."""

from __future__ import annotations

import json
import logging

from sibyl.markets.base import Side
from sibyl.monitoring import trade_logger
from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig, _JsonFormatter
from sibyl.risk.kill_switch import KillSwitchEvent
from sibyl.risk.risk_manager import RiskCheckResult
from sibyl.trading.signal import Signal


def _make_signal(**kwargs) -> Signal:
    defaults = dict(
        contract_id="KXNFL-KC",
        side=Side.YES,
        quantity=10,
        price_cents=62,
        edge_cents=7,
        model_prob=0.69,
        confidence=0.82,
        strategy="directional",
    )
    defaults.update(kwargs)
    return Signal(**defaults)


class _CaptureHandler(logging.Handler):
    """Handler that captures log records for testing."""

    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord):
        self.records.append(record)


def _make_logger_with_capture() -> tuple[TradeLogger, _CaptureHandler]:
    """Create a TradeLogger with no filesystem and a capture handler."""
    tl = TradeLogger(TradeLoggerConfig(log_dir=""))
    handler = _CaptureHandler()
    handler.setFormatter(_JsonFormatter())
    tl._logger.addHandler(handler)
    return tl, handler


# ============================================================
# Initialization
# ============================================================


class TestInit:
    def test_default_config(self):
        tl = TradeLogger(TradeLoggerConfig(log_dir=""))
        assert tl.config.max_file_size_mb == 50

    def test_no_filesystem_when_empty_dir(self):
        """log_dir='' skips filesystem setup (no handlers from RotatingFileHandler)."""
        tl = TradeLogger(TradeLoggerConfig(log_dir=""))
        # Only the NullHandler from logging, not a RotatingFileHandler
        file_handlers = [
            h for h in tl._logger.handlers if isinstance(h, logging.handlers.RotatingFileHandler)
        ]
        assert len(file_handlers) == 0

    def test_reused_id_does_not_inherit_a_dead_loggers_file(self, tmp_path, monkeypatch):
        """id() is recycled after collection; a new book must not write into the old one's file."""
        monkeypatch.setattr(trade_logger, "id", lambda _obj: 1, raising=False)
        first = TradeLogger(TradeLoggerConfig(log_dir=str(tmp_path)))
        second = TradeLogger(TradeLoggerConfig(log_dir=""))
        assert second._logger is first._logger
        assert second._logger.handlers == []
        assert first._handler.stream is None  # closed, not just detached


# ============================================================
# Signal logging
# ============================================================


class TestSignalLogging:
    def test_basic(self):
        tl, handler = _make_logger_with_capture()
        signal = _make_signal()
        tl.log_signal(signal)
        assert len(handler.records) == 1
        assert handler.records[0].event == "signal"  # type: ignore[attr-defined]

    def test_with_risk_result(self):
        tl, handler = _make_logger_with_capture()
        signal = _make_signal()
        result = RiskCheckResult(
            approved=False,
            signal=signal,
            reason="kill switch active",
            layer="kill_switch",
        )
        tl.log_signal(signal, result)
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert data["risk_approved"] is False
        assert data["risk_reason"] == "kill switch active"


# ============================================================
# Fill logging
# ============================================================


class TestFillLogging:
    def test_basic(self):
        tl, handler = _make_logger_with_capture()
        tl.log_fill("KXNFL-KC", "yes", 62, 10)
        assert handler.records[0].event == "fill"  # type: ignore[attr-defined]

    def test_with_pnl(self):
        tl, handler = _make_logger_with_capture()
        tl.log_fill("KXNFL-KC", "yes", 62, 10, pnl_cents=80)
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert data["pnl_cents"] == 80

    def test_strategy_and_order_id_in_jsonl(self):
        tl, handler = _make_logger_with_capture()
        tl.log_fill(
            "KXNFL-KC",
            "yes",
            62,
            10,
            strategy="directional",
            order_id="abc-1",
        )
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert data["strategy"] == "directional"
        assert data["order_id"] == "abc-1"

    def test_skips_trade_recorder_without_account_or_domain(self, monkeypatch):
        """No account/domain → JSONL only, no DB call."""
        from unittest.mock import MagicMock

        recorder_cls = MagicMock()
        monkeypatch.setattr("sibyl.positions.trade_recorder.TradeRecorder", recorder_cls)
        tl, _ = _make_logger_with_capture()
        out = tl.log_fill("X", "yes", 50, 1)
        assert out is None
        recorder_cls.assert_not_called()

    def test_calls_trade_recorder_when_account_and_domain_set(self, monkeypatch):
        from unittest.mock import MagicMock

        instance = MagicMock()
        instance.record_fill.return_value = 42
        recorder_cls = MagicMock(return_value=instance)
        monkeypatch.setattr("sibyl.positions.trade_recorder.TradeRecorder", recorder_cls)

        tl, _ = _make_logger_with_capture()
        out = tl.log_fill(
            "KXCPI-26MAY-T3.0",
            "yes",
            55,
            37,
            account="paper:economics",
            domain="economics",
            broker="paper",
            strategy="kalshi_directional",
            feature_snapshot={"edge_cents": 12},
            model_version_id="economics_v3",
            active_lesson_ids=[312, 415],
            regime_tag="rth:weekday",
            decision_path="should_trade:edge>5",
        )
        assert out == 42
        kwargs = instance.record_fill.call_args.kwargs
        # Side gets uppercased to match the trades table CHECK constraint.
        assert kwargs["side"] == "YES"
        assert kwargs["account"] == "paper:economics"
        assert kwargs["domain"] == "economics"
        assert kwargs["active_lesson_ids"] == [312, 415]
        assert kwargs["regime_tag"] == "rth:weekday"

    def test_record_to_trades_false_disables_db_write(self, monkeypatch):
        from unittest.mock import MagicMock

        recorder_cls = MagicMock()
        monkeypatch.setattr("sibyl.positions.trade_recorder.TradeRecorder", recorder_cls)
        tl, _ = _make_logger_with_capture()
        out = tl.log_fill(
            "X",
            "yes",
            50,
            1,
            account="paper:x",
            domain="economics",
            record_to_trades=False,
        )
        assert out is None
        recorder_cls.assert_not_called()

    def test_recorder_failure_does_not_break_jsonl(self, monkeypatch):
        from unittest.mock import MagicMock

        instance = MagicMock()
        instance.record_fill.side_effect = RuntimeError("db down")
        recorder_cls = MagicMock(return_value=instance)
        monkeypatch.setattr("sibyl.positions.trade_recorder.TradeRecorder", recorder_cls)

        tl, handler = _make_logger_with_capture()
        out = tl.log_fill(
            "X",
            "yes",
            50,
            1,
            account="paper:x",
            domain="economics",
        )
        # JSONL line still emitted; trades-table write returned None.
        assert out is None
        assert handler.records[0].event == "fill"  # type: ignore[attr-defined]


# ============================================================
# Risk logging
# ============================================================


class TestRiskLogging:
    def test_breach(self):
        tl, handler = _make_logger_with_capture()
        signal = _make_signal()
        result = RiskCheckResult(
            approved=False,
            signal=signal,
            reason="position limit exceeded",
            layer="position_limits",
            original_quantity=10,
        )
        tl.log_risk_breach(result)
        assert handler.records[0].event == "risk_breach"  # type: ignore[attr-defined]
        assert handler.records[0].levelno == logging.WARNING

    def test_kill_switch_critical(self):
        tl, handler = _make_logger_with_capture()
        event = KillSwitchEvent(
            reason="daily_loss",
            trigger_value=0.12,
            threshold=0.10,
            equity_at_trigger_cents=88_000,
            peak_equity_cents=100_000,
            positions_open=3,
            orders_open=1,
        )
        tl.log_kill_switch(event)
        assert handler.records[0].event == "kill_switch"  # type: ignore[attr-defined]
        assert handler.records[0].levelno == logging.CRITICAL


# ============================================================
# Equity snapshot
# ============================================================


class TestEquitySnapshot:
    def test_snapshot(self):
        tl, handler = _make_logger_with_capture()
        tl.log_equity_snapshot(100_000, 500, -200, 12)
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert data["equity_cents"] == 100_000
        assert data["trade_count"] == 12


# ============================================================
# JSON format
# ============================================================


class TestSignalMetadata:
    def test_metadata_included_when_present(self):
        """log_signal includes metadata in event_data when signal has metadata."""
        tl, handler = _make_logger_with_capture()
        signal = _make_signal(metadata={"iv": 0.65, "regime": "trending"})
        tl.log_signal(signal)
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert "metadata" in data
        assert data["metadata"]["iv"] == 0.65
        assert data["metadata"]["regime"] == "trending"

    def test_metadata_omitted_when_empty(self):
        """log_signal omits metadata when signal has empty metadata."""
        tl, handler = _make_logger_with_capture()
        signal = _make_signal()  # default metadata={}
        tl.log_signal(signal)
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert "metadata" not in data


# ============================================================
# Settlement logging
# ============================================================


class TestSettlementLogging:
    def test_all_fields(self):
        """log_settlement with all optional fields populated."""
        tl, handler = _make_logger_with_capture()
        tl.log_settlement(
            contract_id="KXBTC-260215-T100000",
            outcome_yes=True,
            realized_pnl_cents=500,
            predicted_prob=0.72,
            side="yes",
            entry_price_cents=55,
            settlement_price_cents=100,
            metadata={"model_version": "v1"},
        )
        assert len(handler.records) == 1
        assert handler.records[0].event == "settlement"  # type: ignore[attr-defined]
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert data["contract_id"] == "KXBTC-260215-T100000"
        assert data["outcome_yes"] is True
        assert data["realized_pnl_cents"] == 500
        assert data["predicted_prob"] == 0.72
        assert data["side"] == "yes"
        assert data["entry_price_cents"] == 55
        assert data["settlement_price_cents"] == 100
        assert data["metadata"] == {"model_version": "v1"}

    def test_minimal_fields(self):
        """log_settlement with only required fields."""
        tl, handler = _make_logger_with_capture()
        tl.log_settlement(
            contract_id="KXETH-260215-T3000",
            outcome_yes=False,
            realized_pnl_cents=-200,
        )
        assert len(handler.records) == 1
        data = handler.records[0].event_data  # type: ignore[attr-defined]
        assert data["contract_id"] == "KXETH-260215-T3000"
        assert data["outcome_yes"] is False
        assert data["realized_pnl_cents"] == -200
        assert data["settlement_price_cents"] == 0
        # Optional fields should not appear
        assert "predicted_prob" not in data
        assert "side" not in data
        assert "entry_price_cents" not in data
        assert "metadata" not in data


# ============================================================
# JSON format
# ============================================================


class TestJsonFormat:
    def test_valid_json(self):
        tl, handler = _make_logger_with_capture()
        tl.log_fill("KXNFL-KC", "yes", 62, 10)
        formatted = handler.formatter.format(handler.records[0])
        parsed = json.loads(formatted)
        assert isinstance(parsed, dict)

    def test_required_fields(self):
        tl, handler = _make_logger_with_capture()
        tl.log_fill("KXNFL-KC", "yes", 62, 10)
        formatted = handler.formatter.format(handler.records[0])
        parsed = json.loads(formatted)
        assert "timestamp" in parsed
        assert "event" in parsed
        assert "data" in parsed


class TestDomainStamp:
    """A shared log is attributable only if each row names its book (#2763)."""

    def _rows(self, tmp_path, book_domain, snap):
        import json

        from sibyl.monitoring.trade_logger import TradeLogger, TradeLoggerConfig

        tl = TradeLogger(TradeLoggerConfig(log_dir=str(tmp_path), domain=book_domain))
        tl._log(20, "custom", dict(snap))
        for h in tl._logger.handlers:
            h.flush()
        return [json.loads(line) for line in (tmp_path / "trades.jsonl").read_text().splitlines()]

    def test_single_domain_is_stamped(self, tmp_path):
        assert self._rows(tmp_path, "nhl", {"x": 1})[0]["data"] == {"x": 1, "domain": "nhl"}

    def test_existing_domain_is_not_overwritten(self, tmp_path):
        assert self._rows(tmp_path, "nhl", {"domain": "weather"})[0]["data"]["domain"] == "weather"

    def test_multi_domain_and_none_stamp_nothing(self, tmp_path):
        assert "domain" not in self._rows(tmp_path / "a", "nfl,nhl", {"x": 1})[0]["data"]
        assert "domain" not in self._rows(tmp_path / "b", None, {"x": 1})[0]["data"]

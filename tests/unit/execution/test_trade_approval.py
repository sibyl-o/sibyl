"""Tests for TradeApprovalGate — Telegram gate on LIVE orders over threshold."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.chat_ops.actions import ChatAction
from sibyl.execution.trade_approval import ApprovalDenied, TradeApprovalGate


def _action(
    action_id: int = 1,
    status: str = "pending",
    resolved_by: str | None = None,
) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind="TRADE",
        payload={"ticker": "X", "notional_usd": 500.0},
        requested_by="host:1:user",
        requested_at=now,
        expires_at=now,
        status=status,
        resolved_at=now if status != "pending" else None,
        resolved_by=resolved_by,
    )


@pytest.fixture
def fake_clock():
    """Returns a (now, sleep) pair where sleep advances the clock."""
    state = {"t": 0.0}

    def now() -> float:
        return state["t"]

    def sleep(secs: float) -> None:
        state["t"] += secs

    return now, sleep


# ---- construction --------------------------------------------------


class TestConstruction:
    def test_requires_session_id(self) -> None:
        with pytest.raises(ValueError, match="session_id is required"):
            TradeApprovalGate("", chat_actions=MagicMock())

    def test_uses_env_thresholds_when_unset(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_TRADE_APPROVAL_THRESHOLD_USD", "2500")
        monkeypatch.setenv("SIBYL_TRADE_APPROVAL_TIMEOUT_SECONDS", "120")
        gate = TradeApprovalGate("session-x", chat_actions=MagicMock())
        assert gate.threshold_usd == 2500.0
        assert gate.timeout_seconds == 120

    def test_explicit_overrides_env(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_TRADE_APPROVAL_THRESHOLD_USD", "10000")
        gate = TradeApprovalGate("session-x", chat_actions=MagicMock(), threshold_usd=500.0)
        assert gate.threshold_usd == 500.0


# ---- below-threshold path ------------------------------------------


class TestBelowThreshold:
    def test_no_chat_action_created(self, fake_clock) -> None:
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 100.0
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            timeout_seconds=60,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        result = gate.check(notional_usd=200.0, ticker="AAPL", side="BUY")
        assert result["approved"] is True
        assert result["below_threshold"] is True
        assert result["projected_cumulative_usd"] == 300.0
        ca.request.assert_not_called()

    def test_exactly_at_threshold_below(self, fake_clock) -> None:
        # threshold uses <= so projected == threshold = below
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 800.0
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        result = gate.check(notional_usd=200.0, ticker="AAPL", side="BUY")
        assert result["below_threshold"] is True
        ca.request.assert_not_called()


# ---- above-threshold approval --------------------------------------


class TestAboveThresholdApproval:
    def test_confirmed_returns_approved(self, fake_clock) -> None:
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.request.return_value = 7
        # First poll returns pending, second returns confirmed.
        ca.get.side_effect = [
            _action(7, "pending"),
            _action(7, "confirmed", resolved_by="telegram:user"),
        ]
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            timeout_seconds=60,
            poll_interval_seconds=5,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        result = gate.check(notional_usd=300.0, ticker="NVDA", side="BUY")
        assert result["approved"] is True
        assert result["below_threshold"] is False
        assert result["action_id"] == 7
        assert result["resolved_by"] == "telegram:user"
        ca.request.assert_called_once()
        request_payload = ca.request.call_args[0][1]
        assert request_payload["ticker"] == "NVDA"
        assert request_payload["notional_usd"] == 300.0
        # session_id was passed
        assert ca.request.call_args.kwargs["session_id"] == "s"

    def test_denied_raises(self, fake_clock) -> None:
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.request.return_value = 11
        ca.get.return_value = _action(11, "denied", resolved_by="telegram:user")
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            timeout_seconds=60,
            poll_interval_seconds=5,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        with pytest.raises(ApprovalDenied, match="DENIED"):
            gate.check(notional_usd=200.0, ticker="MSFT", side="SELL")

    def test_timeout_raises(self, fake_clock) -> None:
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.request.return_value = 22
        # Always pending — clock advances via sleep until past deadline
        ca.get.return_value = _action(22, "pending")
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            timeout_seconds=10,
            poll_interval_seconds=5,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        with pytest.raises(ApprovalDenied, match="TIMEOUT"):
            gate.check(notional_usd=200.0, ticker="AAPL", side="BUY")

    def test_vanished_action_raises(self, fake_clock) -> None:
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.request.return_value = 33
        ca.get.return_value = None
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        with pytest.raises(ApprovalDenied, match="vanished"):
            gate.check(notional_usd=300.0, ticker="X", side="BUY")

    def test_negative_notional_rejected(self) -> None:
        gate = TradeApprovalGate("s", chat_actions=MagicMock())
        with pytest.raises(ValueError, match="notional_usd must be"):
            gate.check(notional_usd=-1.0, ticker="X", side="BUY")


# ---- cumulative-per-session bookkeeping ----------------------------


class TestCumulativeBookkeeping:
    def test_threshold_uses_session_cumulative(self, fake_clock) -> None:
        """Once $900 has been confirmed in this session, a $200 trade
        crosses $1000 threshold and triggers the gate."""
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.request.return_value = 1
        ca.get.return_value = _action(1, "confirmed")
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        gate.check(notional_usd=200.0, ticker="AAPL", side="BUY")
        ca.session_cumulative_notional.assert_called_with("s", kind="TRADE")
        ca.request.assert_called_once()  # gate fired

    def test_first_trade_in_session_below_threshold_no_gate(self, fake_clock) -> None:
        """Trades sized 1.5x the threshold individually still hit the gate
        on the first trade — projected cumulative includes this trade."""
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 0.0
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        gate.check(notional_usd=500.0, ticker="A", side="BUY")
        ca.request.assert_not_called()

    def test_first_oversized_trade_triggers_gate(self, fake_clock) -> None:
        """A single $1500 trade with 0 cumulative DOES gate (projected > 1000)."""
        now, sleep = fake_clock
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 0.0
        ca.request.return_value = 99
        ca.get.return_value = _action(99, "confirmed")
        gate = TradeApprovalGate(
            "s",
            mode="live",
            threshold_usd=1000.0,
            chat_actions=ca,
            sleep_fn=sleep,
            time_fn=now,
        )
        gate.check(notional_usd=1500.0, ticker="A", side="BUY")
        ca.request.assert_called_once()


# ---- mode dispatch: off + observe ----------------------------------


class TestOffMode:
    def test_off_mode_short_circuits(self) -> None:
        """`off` is the default for paper traders — gate never touches DB."""
        ca = MagicMock()
        gate = TradeApprovalGate("s", mode="off", chat_actions=ca)
        result = gate.check(notional_usd=5000.0, ticker="X", side="BUY")
        assert result["approved"] is True
        assert result["mode"] == "off"
        # Critically — no PG roundtrip, no chat_action write.
        ca.session_cumulative_notional.assert_not_called()
        ca.request.assert_not_called()
        ca.record_auto_executed.assert_not_called()

    def test_off_is_env_default_when_unset(self, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_TRADE_APPROVAL_MODE", raising=False)
        gate = TradeApprovalGate("s", chat_actions=MagicMock())
        assert gate.mode == "off"


class TestObserveMode:
    def test_observe_below_threshold_no_chat_action(self) -> None:
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 100.0
        gate = TradeApprovalGate("s", mode="observe", threshold_usd=1000.0, chat_actions=ca)
        result = gate.check(notional_usd=200.0, ticker="AAPL", side="BUY")
        assert result["approved"] is True
        assert result["below_threshold"] is True
        ca.record_auto_executed.assert_not_called()

    def test_observe_above_threshold_records_auto_executed(self) -> None:
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.record_auto_executed.return_value = 42
        gate = TradeApprovalGate("s", mode="observe", threshold_usd=1000.0, chat_actions=ca)
        result = gate.check(notional_usd=300.0, ticker="BTC-USD", side="BUY")
        assert result["approved"] is True
        assert result["below_threshold"] is False
        assert result["mode"] == "observe"
        assert result["action_id"] == 42
        ca.record_auto_executed.assert_called_once()
        kwargs = ca.record_auto_executed.call_args.kwargs
        assert kwargs["kind"] == "TRADE"
        assert kwargs["actor"] == "auto:paper"
        assert kwargs["payload"]["ticker"] == "BTC-USD"
        assert kwargs["payload"]["mode"] == "observe"
        # Critically — `request` (the blocking-pending path) is NEVER called.
        ca.request.assert_not_called()

    def test_observe_substrate_failure_does_not_block(self) -> None:
        """ChatActions outage must not stop the paper trader."""
        ca = MagicMock()
        ca.session_cumulative_notional.return_value = 900.0
        ca.record_auto_executed.side_effect = RuntimeError("PG down")
        gate = TradeApprovalGate("s", mode="observe", threshold_usd=1000.0, chat_actions=ca)
        result = gate.check(notional_usd=300.0, ticker="X", side="BUY")
        assert result["approved"] is True
        assert result["action_id"] == -1


class TestModeValidation:
    def test_invalid_mode_raises(self) -> None:
        with pytest.raises(ValueError, match="invalid mode"):
            TradeApprovalGate("s", mode="banana", chat_actions=MagicMock())

    def test_invalid_env_mode_falls_back_to_default(self, monkeypatch, caplog) -> None:
        monkeypatch.setenv("SIBYL_TRADE_APPROVAL_MODE", "yolo")
        with caplog.at_level("WARNING"):
            gate = TradeApprovalGate("s", chat_actions=MagicMock())
        assert gate.mode == "off"
        assert any("invalid SIBYL_TRADE_APPROVAL_MODE" in r.message for r in caplog.records)

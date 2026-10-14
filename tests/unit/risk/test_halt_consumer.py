"""Tests for halt_consumer — confirmed HALT actions → halt.json."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.chat_ops.actions import ChatAction
from sibyl.risk.halt_consumer import _process_halt, consume_pending_halts


def _confirmed_action(
    action_id: int = 1,
    reason: str = "stop_loss",
    resolved_by: str = "telegram:5528870359",
) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind="HALT",
        payload={"reason": reason},
        requested_by="host:1:user",
        requested_at=now,
        expires_at=now,
        status="confirmed",
        resolved_at=now,
        resolved_by=resolved_by,
    )


def _denied_action(action_id: int = 2) -> ChatAction:
    a = _confirmed_action(action_id=action_id)
    a.status = "denied"
    return a


# ---- _process_halt -------------------------------------------------


class TestProcessHalt:
    def test_confirmed_writes_halt_json(self) -> None:
        action = _confirmed_action(action_id=42, reason="testreason")
        ipc = MagicMock()
        outcome = _process_halt(action, ipc)
        ipc.write_halt.assert_called_once()
        written_reason = ipc.write_halt.call_args[0][0]
        assert "testreason" in written_reason
        assert "action_id=42" in written_reason
        assert outcome["halt_written"] is True
        assert outcome["reason"] == "testreason"

    def test_denied_no_side_effect(self) -> None:
        action = _denied_action()
        ipc = MagicMock()
        outcome = _process_halt(action, ipc)
        ipc.write_halt.assert_not_called()
        assert outcome["denied"] is True

    def test_unexpected_status_raises(self) -> None:
        action = _confirmed_action()
        action.status = "pending"
        ipc = MagicMock()
        try:
            _process_halt(action, ipc)
        except RuntimeError as e:
            assert "unexpected status" in str(e)
        else:  # pragma: no cover
            raise AssertionError("RuntimeError expected")


# ---- consume_pending_halts ----------------------------------------


class TestConsumePendingHalts:
    def test_no_pending_returns_zero_counts(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = []
        ipc = MagicMock()
        counts = consume_pending_halts(chat_actions=ca, ipc_bridge=ipc)
        assert counts == {"halts_written": 0, "denies_acked": 0, "errors": 0}

    def test_confirmed_action_writes_halt_and_marks_consumed(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = [_confirmed_action(action_id=7)]
        ipc = MagicMock()
        counts = consume_pending_halts(chat_actions=ca, ipc_bridge=ipc)
        ipc.write_halt.assert_called_once()
        from sibyl.chat_ops.actions import HALT_EFFECT, HALT_EFFECT_NOTE

        ca.mark_consumed.assert_called_once_with(
            7,
            outcome={
                "halt_written": True,
                "reason": "stop_loss",
                "resolved_by": "telegram:5528870359",
                # What the global halt.json really stops (literal pin:
                # tests/unit/risk/test_halt_answers_honest.py).
                "effect": HALT_EFFECT,
                "note": HALT_EFFECT_NOTE,
            },
        )
        assert counts["halts_written"] == 1
        assert counts["denies_acked"] == 0
        assert counts["errors"] == 0

    def test_denied_action_acked_no_halt(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = [_denied_action(action_id=8)]
        ipc = MagicMock()
        counts = consume_pending_halts(chat_actions=ca, ipc_bridge=ipc)
        ipc.write_halt.assert_not_called()
        ca.mark_consumed.assert_called_once()
        assert counts["denies_acked"] == 1

    def test_mixed_batch_handled_independently(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = [
            _confirmed_action(action_id=10),
            _denied_action(action_id=11),
            _confirmed_action(action_id=12, reason="velocity_trigger"),
        ]
        ipc = MagicMock()
        counts = consume_pending_halts(chat_actions=ca, ipc_bridge=ipc)
        assert ipc.write_halt.call_count == 2
        assert ca.mark_consumed.call_count == 3
        assert counts["halts_written"] == 2
        assert counts["denies_acked"] == 1

    def test_ipc_failure_logged_but_doesnt_stop_batch(self) -> None:
        """If one halt fails to write, the next one in the batch still runs."""
        ca = MagicMock()
        ca.consumable.return_value = [
            _confirmed_action(action_id=20),
            _confirmed_action(action_id=21),
        ]
        ipc = MagicMock()
        # First write_halt raises; second succeeds
        ipc.write_halt.side_effect = [OSError("disk full"), None]
        counts = consume_pending_halts(chat_actions=ca, ipc_bridge=ipc)
        assert counts["errors"] == 1
        assert counts["halts_written"] == 1  # second one succeeded
        # Both should still get marked consumed (one with error outcome, one with success)
        assert ca.mark_consumed.call_count == 2

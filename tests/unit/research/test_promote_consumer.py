"""Tests for promote_consumer — confirmed PROMOTE actions → registry update."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.chat_ops.actions import ChatAction
from sibyl.research.promote_consumer import _process_promote, consume_pending_promotes


def _confirmed_action(
    action_id: int = 1,
    model_id: str = "winner-v7c",
    target_status: str = "shadow_production",
) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind="PROMOTE",
        payload={"model_id": model_id, "target_status": target_status},
        requested_by="host:1:user",
        requested_at=now,
        expires_at=now,
        status="confirmed",
        resolved_at=now,
        resolved_by="telegram:5528870359",
    )


def _denied_action(action_id: int = 2) -> ChatAction:
    a = _confirmed_action(action_id=action_id)
    a.status = "denied"
    return a


# ---- _process_promote ----------------------------------------------


class TestProcessPromote:
    def test_confirmed_calls_registry_promote(self) -> None:
        action = _confirmed_action(model_id="m1", target_status="production")
        registry = MagicMock()
        outcome = _process_promote(action, registry)
        registry.promote.assert_called_once_with("m1", to_status="production")
        assert outcome["promoted"] is True
        assert outcome["model_id"] == "m1"
        assert outcome["target_status"] == "production"

    def test_denied_no_side_effect(self) -> None:
        action = _denied_action()
        registry = MagicMock()
        outcome = _process_promote(action, registry)
        registry.promote.assert_not_called()
        assert outcome["denied"] is True

    def test_missing_payload_raises(self) -> None:
        action = _confirmed_action()
        action.payload = {}
        registry = MagicMock()
        try:
            _process_promote(action, registry)
        except ValueError as e:
            assert "missing model_id" in str(e)
        else:  # pragma: no cover
            raise AssertionError("ValueError expected")


# ---- consume_pending_promotes -------------------------------------


class TestConsumePendingPromotes:
    def test_no_pending_returns_zero(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = []
        registry = MagicMock()
        counts = consume_pending_promotes(chat_actions=ca, registry=registry)
        assert counts == {"promoted": 0, "denied_acked": 0, "errors": 0}

    def test_confirmed_promotes_and_marks_consumed(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = [
            _confirmed_action(action_id=10, model_id="winner", target_status="shadow_production"),
        ]
        registry = MagicMock()
        counts = consume_pending_promotes(chat_actions=ca, registry=registry)
        registry.promote.assert_called_once_with("winner", to_status="shadow_production")
        ca.mark_consumed.assert_called_once()
        assert counts["promoted"] == 1

    def test_mixed_batch(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = [
            _confirmed_action(action_id=20),
            _denied_action(action_id=21),
        ]
        registry = MagicMock()
        counts = consume_pending_promotes(chat_actions=ca, registry=registry)
        assert registry.promote.call_count == 1
        assert ca.mark_consumed.call_count == 2
        assert counts["promoted"] == 1
        assert counts["denied_acked"] == 1

    def test_registry_failure_caught(self) -> None:
        ca = MagicMock()
        ca.consumable.return_value = [_confirmed_action(action_id=30)]
        registry = MagicMock()
        registry.promote.side_effect = KeyError("model not found")
        counts = consume_pending_promotes(chat_actions=ca, registry=registry)
        assert counts["errors"] == 1
        # Action should still be marked consumed with error outcome to prevent re-fire
        ca.mark_consumed.assert_called_once()

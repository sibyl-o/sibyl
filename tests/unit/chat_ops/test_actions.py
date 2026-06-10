"""Tests for ChatActions (PG-backed, mocked)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from sibyl.chat_ops.actions import (
    TERMINAL_STATUSES,
    VALID_KINDS,
    VALID_STATUSES,
    ChatAction,
    ChatActions,
    _default_requester,
)


def _row(
    action_id: int = 1,
    kind: str = "HALT",
    payload: dict | None = None,
    status: str = "pending",
    requested_by: str = "host:1:user",
    expires_in_seconds: int = 60,
    session_id: str | None = None,
) -> tuple:
    now = datetime.now(UTC)
    return (
        action_id,
        kind,
        payload if payload is not None else {"reason": "test"},
        requested_by,
        now,
        now + timedelta(seconds=expires_in_seconds),
        status,
        now if status not in {"pending"} else None,  # resolved_at
        "host:2:user" if status not in {"pending"} else None,  # resolved_by
        now if status == "consumed" else None,  # consumed_at
        None,  # consumed_outcome
        None,  # telegram_message_id
        session_id,
    )


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db, cur


# ---- constants ------------------------------------------------------


class TestConstants:
    def test_kinds_complete(self) -> None:
        assert {"HALT", "GATE", "TRADE", "PROMOTE", "DEPRECATE"}.issubset(VALID_KINDS)

    def test_statuses_complete(self) -> None:
        assert {"pending", "confirmed", "denied", "expired", "consumed"}.issubset(VALID_STATUSES)

    def test_terminal_subset(self) -> None:
        assert TERMINAL_STATUSES == {"denied", "expired", "consumed"}


# ---- ChatAction dataclass ------------------------------------------


class TestChatActionDataclass:
    def test_from_row_basic(self) -> None:
        row = _row(action_id=42, kind="HALT", payload={"reason": "stop_loss"})
        a = ChatAction.from_row(row)
        assert a.action_id == 42
        assert a.kind == "HALT"
        assert a.payload == {"reason": "stop_loss"}
        assert a.status == "pending"

    def test_from_row_string_payload(self) -> None:
        row = list(_row())
        row[2] = json.dumps({"reason": "from_json_string"})
        a = ChatAction.from_row(tuple(row))
        assert a.payload == {"reason": "from_json_string"}

    def test_is_expired_false_when_pending_and_not_yet(self) -> None:
        a = ChatAction.from_row(_row(expires_in_seconds=300))
        assert a.is_expired is False

    def test_is_expired_true_when_pending_and_past(self) -> None:
        # Build a row whose expires_at is already in the past
        now = datetime.now(UTC)
        row = list(_row())
        row[5] = now - timedelta(seconds=10)
        a = ChatAction.from_row(tuple(row))
        assert a.is_expired is True


# ---- request --------------------------------------------------------


class TestRequest:
    def test_basic_returns_action_id(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (99,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            aid = ca.request("HALT", {"reason": "stop_loss"}, expires_in_seconds=60)
        assert aid == 99
        sql, args = cur.execute.call_args[0]
        assert "INSERT INTO chat_actions" in sql
        assert args[0] == "HALT"
        assert json.loads(args[1]) == {"reason": "stop_loss"}

    def test_invalid_kind_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(ValueError, match="invalid kind"):
                ca.request("BOGUS", {})

    def test_non_dict_payload_raises(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(TypeError, match="payload must be dict"):
                ca.request("HALT", ["not a dict"])  # type: ignore[arg-type]

    def test_zero_expiry_rejected(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(ValueError, match="expires_in_seconds"):
                ca.request("HALT", {}, expires_in_seconds=0)

    def test_session_id_persisted(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (1,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.request("TRADE", {"notional_usd": 500}, session_id="run-123")
        args = cur.execute.call_args[0][1]
        assert args[4] == "run-123"


# ---- record_auto_executed (P0-6/P0-7) ------------------------------


class TestRecordAutoExecuted:
    def test_inserts_with_status_consumed(self, fake_db) -> None:
        """Auto-executed actions skip pending/confirmed and land directly
        as 'consumed' so the Telegram poller (which filters
        status='pending') never tries to deliver them."""
        db, cur = fake_db
        cur.fetchone.return_value = (42,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            action_id = ca.record_auto_executed(
                kind="PROMOTE",
                payload={"model_id": "crypto_v17", "target_status": "shadow_production"},
                actor="auto:tournament",
                outcome={"promoted_to": "shadow_production"},
            )
        assert action_id == 42
        # The INSERT statement should hard-code status='consumed'
        sql = cur.execute.call_args[0][0]
        assert "'consumed'" in sql
        # outcome merged with auto_executed=True
        args = cur.execute.call_args[0][1]
        outcome_json = args[-1]
        outcome = json.loads(outcome_json)
        assert outcome["auto_executed"] is True
        assert outcome["promoted_to"] == "shadow_production"

    def test_default_outcome_includes_auto_executed_marker(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (1,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.record_auto_executed(kind="DEPRECATE", payload={"x": 1})
        args = cur.execute.call_args[0][1]
        outcome = json.loads(args[-1])
        assert outcome == {"auto_executed": True}

    def test_invalid_kind_raises(self, fake_db) -> None:
        db, _cur = fake_db
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(ValueError, match="invalid kind"):
                ca.record_auto_executed(kind="BOGUS", payload={})

    def test_non_dict_payload_raises(self, fake_db) -> None:
        db, _cur = fake_db
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(TypeError, match="payload must be dict"):
                ca.record_auto_executed(kind="PROMOTE", payload="not a dict")  # type: ignore[arg-type]

    def test_event_hook_fires_with_auto_executed_marker(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (7,)
        events: list[dict] = []
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions(event_hook=lambda evt: events.append(evt))
            ca.record_auto_executed(kind="PROMOTE", payload={"model_id": "x"})
        assert len(events) == 1
        evt = events[0]
        assert evt["status"] == "consumed"
        assert evt["auto_executed"] is True
        assert evt["kind"] == "PROMOTE"


class TestRecordPromotionApproval:
    def test_promotion_approval_kind_is_valid(self) -> None:
        # The consumer (paper_soak) was written for this kind long before a
        # producer or schema existed — guard against it being dropped again.
        assert "PROMOTION_APPROVAL" in VALID_KINDS

    def test_inserts_confirmed_not_consumed(self, fake_db) -> None:
        """An operator approval is a human 'yes' → status='confirmed' (which
        paper_soak reads as approved), NOT 'consumed'/auto_executed."""
        db, cur = fake_db
        cur.fetchone.return_value = (50,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            action_id = ca.record_promotion_approval(
                "crypto", model_id="crypto_v17", approved_by="dro"
            )
        assert action_id == 50
        sql, args = cur.execute.call_args[0]
        assert "INSERT INTO chat_actions" in sql
        assert "'PROMOTION_APPROVAL'" in sql
        assert "'confirmed'" in sql
        assert "auto_executed" not in sql  # not an auto-execution
        payload = json.loads(args[0])
        assert payload["domain"] == "crypto"
        assert payload["model_id"] == "crypto_v17"
        assert args[1] == "dro"  # requested_by
        assert args[2] == "dro"  # resolved_by

    def test_payload_extra_merged(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (51,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.record_promotion_approval(
                "crypto",
                model_id=None,
                approved_by="dro",
                payload_extra={"verdict_at_approval": "READY_FOR_APPROVAL", "forced": False},
            )
        payload = json.loads(cur.execute.call_args[0][1][0])
        assert payload["model_id"] is None
        assert payload["verdict_at_approval"] == "READY_FOR_APPROVAL"
        assert payload["forced"] is False

    def test_event_hook_fires_confirmed(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (52,)
        events: list[dict] = []
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions(event_hook=lambda evt: events.append(evt))
            ca.record_promotion_approval("nhl", model_id="nhl_v2", approved_by="dro")
        assert len(events) == 1
        assert events[0]["status"] == "confirmed"
        assert events[0]["kind"] == "PROMOTION_APPROVAL"
        assert events[0]["domain"] == "nhl"


# ---- resolve (confirm / deny) --------------------------------------


class TestResolve:
    def test_confirm_atomic_pending_only(self, fake_db) -> None:
        """SQL must reject the update if the row isn't still pending+unexpired."""
        db, cur = fake_db
        cur.rowcount = 1
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.confirm(7, resolved_by="user@phone")
        sql = cur.execute.call_args[0][0]
        assert "UPDATE chat_actions" in sql
        assert "status=%s" in sql
        assert "status='pending'" in sql
        assert "expires_at > now()" in sql

    def test_confirm_raises_when_not_pending(self, fake_db) -> None:
        db, cur = fake_db
        # First UPDATE returns rowcount=0; introspection SELECT returns the row
        cur.rowcount = 0
        cur.fetchone.return_value = ("denied", datetime.now(UTC) + timedelta(minutes=5))
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(RuntimeError, match="cannot be resolved"):
                ca.confirm(7)

    def test_confirm_raises_when_action_missing(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 0
        cur.fetchone.return_value = None
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(KeyError, match="not found"):
                ca.confirm(999)

    def test_deny_uses_same_atomic_path(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 1
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.deny(11, resolved_by="user@phone", consumed_outcome={"reason": "rejected"})
        sql, args = cur.execute.call_args[0]
        assert args[0] == "denied"
        assert json.loads(args[2]) == {"reason": "rejected"}


# ---- pending / consumable / mark_consumed --------------------------


class TestProducerConsumer:
    def test_pending_filters_by_kind_and_expiry(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(kind="HALT")]
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            results = ca.pending(kinds=["HALT"], limit=10)
        assert len(results) == 1
        sql = cur.execute.call_args[0][0]
        assert "status='pending'" in sql
        assert "expires_at > now()" in sql

    def test_pending_invalid_kind_rejected(self, fake_db) -> None:
        db, _ = fake_db
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(ValueError, match="invalid kind"):
                ca.pending(kinds=["BOGUS"])

    def test_consumable_returns_resolved_unconsumed(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(status="confirmed"), _row(status="denied")]
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            results = ca.consumable(kinds=["HALT"])
        assert len(results) == 2
        sql = cur.execute.call_args[0][0]
        assert "status IN ('confirmed', 'denied')" in sql

    def test_mark_consumed_idempotency_guard(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 0
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            with pytest.raises(RuntimeError, match="cannot consume"):
                ca.mark_consumed(7)

    def test_mark_consumed_writes_outcome(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 1
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.mark_consumed(7, outcome={"side_effect_completed": True})
        sql, args = cur.execute.call_args[0]
        assert "status='consumed'" in sql
        assert json.loads(args[0]) == {"side_effect_completed": True}


# ---- expire_pending sweep -------------------------------------------


class TestExpirePending:
    def test_returns_count_of_rows_swept(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 3
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            n = ca.expire_pending()
        assert n == 3
        sql = cur.execute.call_args[0][0]
        assert "status='expired'" in sql
        assert "expires_at <= now()" in sql

    def test_returns_zero_when_nothing_to_sweep(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 0
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            assert ca.expire_pending() == 0


# ---- session-cumulative bookkeeping (A4 trade approval) ------------


class TestSessionCumulative:
    def test_only_counts_confirmed_and_consumed(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (2350.0,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            total = ca.session_cumulative_notional("run-123", kind="TRADE")
        assert total == 2350.0
        sql, args = cur.execute.call_args[0]
        assert "status IN ('confirmed', 'consumed')" in sql
        assert "session_id=%s" in sql
        assert args[0] == "run-123"

    def test_returns_zero_when_no_rows(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchone.return_value = (None,)
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            assert ca.session_cumulative_notional("empty-session") == 0.0


# ---- list_recent ----------------------------------------------------


class TestListRecent:
    def test_unfiltered(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(action_id=i) for i in (1, 2, 3)]
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            assert len(ca.list_recent(limit=10)) == 3

    def test_filtered_by_session_and_kind(self, fake_db) -> None:
        db, cur = fake_db
        cur.fetchall.return_value = [_row(session_id="run-x", kind="TRADE")]
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions()
            ca.list_recent(session_id="run-x", kind="TRADE")
        sql, args = cur.execute.call_args[0]
        assert "session_id = %s" in sql
        assert "kind = %s" in sql
        assert args == ("run-x", "TRADE", 50)


# ---- event hook (Phase 2: live-update fan-out) ---------------------


class TestEventHook:
    def test_confirm_invokes_hook_with_status_event(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 1
        events: list[dict] = []
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ca = ChatActions(event_hook=events.append)
            ca.confirm(7, resolved_by="alice")
        assert len(events) == 1
        assert events[0]["event"] == "chat_action_state_change"
        assert events[0]["action_id"] == 7
        assert events[0]["status"] == "confirmed"
        assert events[0]["resolved_by"] == "alice"

    def test_deny_invokes_hook(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 1
        events: list[dict] = []
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ChatActions(event_hook=events.append).deny(3)
        assert len(events) == 1
        assert events[0]["status"] == "denied"

    def test_mark_consumed_invokes_hook(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 1
        events: list[dict] = []
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            ChatActions(event_hook=events.append).mark_consumed(11)
        assert len(events) == 1
        assert events[0]["status"] == "consumed"
        assert events[0]["action_id"] == 11

    def test_expire_pending_emits_only_when_rows_swept(self, fake_db) -> None:
        db, cur = fake_db
        cur.rowcount = 0
        events: list[dict] = []
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            n = ChatActions(event_hook=events.append).expire_pending()
        assert n == 0
        assert events == []  # no rows swept → no event

        cur.rowcount = 4
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            n = ChatActions(event_hook=events.append).expire_pending()
        assert n == 4
        assert len(events) == 1
        assert events[0]["status"] == "expired"
        assert events[0]["swept_count"] == 4

    def test_no_hook_means_no_emit(self, fake_db) -> None:
        """ChatActions() without event_hook stays a pure DB writer."""
        db, cur = fake_db
        cur.rowcount = 1
        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            # Doesn't raise even though no hook is wired.
            ChatActions().confirm(1)

    def test_hook_exception_does_not_break_sql_write(self, fake_db) -> None:
        """A buggy hook must never propagate up — SQL path is sacrosanct."""
        db, cur = fake_db
        cur.rowcount = 1

        def bad_hook(_evt: dict) -> None:
            raise RuntimeError("hook is broken")

        with patch("sibyl.chat_ops.actions.get_db", return_value=db):
            # Confirm completes successfully despite the broken hook.
            ChatActions(event_hook=bad_hook).confirm(99)


# ---- requester id helper -------------------------------------------


class TestDefaultRequester:
    def test_includes_host_pid_user(self, monkeypatch) -> None:
        monkeypatch.setenv("USER", "dro")
        rid = _default_requester()
        assert "dro" in rid
        assert ":" in rid

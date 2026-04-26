"""Tests for ChatActionsListener — PG LISTEN/NOTIFY fan-out for chat_actions.

We don't connect to a real PG; instead we mock psycopg2 at the import
level and feed notifications through the listener's dispatch path.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.chat_ops.notify_listener import (
    CHANNEL,
    ChatActionsListener,
    get_listener,
    reset_listener,
    set_listener,
)


@pytest.fixture(autouse=True)
def _clear_singleton():
    """Reset module-level singleton between tests."""
    reset_listener()
    yield
    reset_listener()


# ---- _dispatch (pure parsing + callback) ----------------------------


class TestDispatch:
    def test_dispatches_well_formed_payload(self) -> None:
        events: list[dict] = []
        listener = ChatActionsListener(on_event=events.append)
        listener._dispatch(
            '{"op":"UPDATE","action_id":42,"kind":"HALT","status":"confirmed","session_id":"s1"}'
        )
        assert len(events) == 1
        e = events[0]
        assert e["event"] == "chat_action_state_change"
        assert e["action_id"] == 42
        assert e["kind"] == "HALT"
        assert e["status"] == "confirmed"
        assert e["session_id"] == "s1"
        assert e["op"] == "UPDATE"
        assert e["source"] == "pg_notify"

    def test_dispatches_insert_op(self) -> None:
        events: list[dict] = []
        listener = ChatActionsListener(on_event=events.append)
        listener._dispatch(
            '{"op":"INSERT","action_id":7,"kind":"GATE","status":"pending","session_id":null}'
        )
        assert events[0]["op"] == "INSERT"
        assert events[0]["session_id"] is None

    def test_malformed_json_is_skipped(self) -> None:
        events: list[dict] = []
        listener = ChatActionsListener(on_event=events.append)
        listener._dispatch("not json {{{")
        assert events == []

    def test_unexpected_payload_shape_is_skipped(self) -> None:
        events: list[dict] = []
        listener = ChatActionsListener(on_event=events.append)
        listener._dispatch('{"foo":"bar"}')  # missing action_id
        assert events == []

    def test_callback_exception_is_swallowed(self) -> None:
        def bad(_evt: dict) -> None:
            raise RuntimeError("subscriber crashed")

        listener = ChatActionsListener(on_event=bad)
        # Must not raise — listener stays alive on bad subscribers.
        listener._dispatch(
            '{"op":"UPDATE","action_id":1,"kind":"HALT","status":"confirmed","session_id":null}'
        )

    def test_loop_dispatch_uses_call_soon_threadsafe(self) -> None:
        events: list[dict] = []
        loop = MagicMock()

        def _record(evt: dict) -> None:
            events.append(evt)

        listener = ChatActionsListener(on_event=_record, loop=loop)
        listener._dispatch(
            '{"op":"UPDATE","action_id":1,"kind":"HALT","status":"confirmed","session_id":null}'
        )
        # Direct callback NOT invoked — instead, scheduled on the loop.
        assert events == []
        loop.call_soon_threadsafe.assert_called_once()
        # The first arg is the bound _safe_invoke; the second is the event dict.
        args = loop.call_soon_threadsafe.call_args.args
        assert args[1]["action_id"] == 1


# ---- start / stop lifecycle -----------------------------------------


class TestLifecycle:
    def test_start_returns_false_when_pg_unavailable(self) -> None:
        # Force psycopg2 import to fail.
        listener = ChatActionsListener(on_event=lambda _: None)
        with patch.object(
            ChatActionsListener,
            "_open_connection",
            return_value=False,
        ):
            assert listener.start() is False
        assert listener.is_alive is False
        assert listener.pg_available is False

    def test_start_returns_true_and_sets_pg_available(self) -> None:
        listener = ChatActionsListener(on_event=lambda _: None)

        def _fake_open(self_ref):  # type: ignore[no-untyped-def]
            self_ref._pg_available = True
            self_ref._conn = MagicMock()
            return True

        with patch.object(
            ChatActionsListener, "_open_connection", autospec=True, side_effect=_fake_open
        ):
            assert listener.start() is True
        assert listener.is_alive is True
        listener.stop()

    def test_stop_is_idempotent(self) -> None:
        listener = ChatActionsListener(on_event=lambda _: None)
        # Stop without start — must not raise.
        listener.stop()
        listener.stop()


# ---- _open_connection (PG layer mocked) -----------------------------


class TestOpenConnection:
    def test_logs_and_returns_false_when_psycopg2_missing(self, monkeypatch) -> None:
        listener = ChatActionsListener(on_event=lambda _: None)

        # Force the inline `import psycopg2` to fail.
        import builtins

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name.startswith("psycopg2"):
                raise ImportError("psycopg2 not installed")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        assert listener._open_connection() is False
        assert listener.pg_available is False

    def test_executes_listen_on_channel(self) -> None:
        listener = ChatActionsListener(
            on_event=lambda _: None, dsn="host=x port=1 dbname=y user=z"
        )
        fake_conn = MagicMock()
        fake_cur = MagicMock()
        fake_conn.cursor.return_value.__enter__.return_value = fake_cur
        with patch("psycopg2.connect", return_value=fake_conn):
            assert listener._open_connection() is True
        # Verify LISTEN command issued
        executed = fake_cur.execute.call_args.args[0]
        assert f"LISTEN {CHANNEL}" in executed
        listener.stop()


# ---- module singleton -----------------------------------------------


class TestSingleton:
    def test_get_returns_none_when_unset(self) -> None:
        assert get_listener() is None

    def test_set_then_get(self) -> None:
        listener = ChatActionsListener(on_event=lambda _: None)
        set_listener(listener)
        assert get_listener() is listener

    def test_reset_stops_and_clears(self) -> None:
        listener = ChatActionsListener(on_event=lambda _: None)
        set_listener(listener)
        reset_listener()
        assert get_listener() is None

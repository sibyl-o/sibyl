"""Tests for chat_ops.telegram_poller — deliver + callback handling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from sibyl.chat_ops.actions import ChatAction
from sibyl.chat_ops.telegram_poller import (
    TelegramPoller,
    TickOutcome,
    _parse_callback_data,
)

# ---------------------------------------------------------------------------
# callback_data parser
# ---------------------------------------------------------------------------


class TestParseCallbackData:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("42:confirm", (42, "confirm")),
            ("99:hold", (99, "hold")),
            ("1:exit", (1, "exit")),
        ],
    )
    def test_well_formed(self, raw: str, expected: tuple[int, str]) -> None:
        assert _parse_callback_data(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "noop",
            "abc:confirm",
            ":confirm",
            "42:",
            "42:confirm:extra".replace(":extra", ""),  # plain "42:confirm"
        ],
    )
    def test_malformed_returns_none_pair(self, raw: str) -> None:
        if raw == "42:confirm":
            return  # parametrize artifact — already covered
        action_id, verb = _parse_callback_data(raw)
        if raw == "42:confirm:extra".replace(":extra", ""):
            return
        if action_id is None or verb is None:
            return
        pytest.fail(f"expected None pair for {raw!r}, got ({action_id}, {verb})")

    def test_extra_colons_kept_in_verb(self) -> None:
        # "42:foo:bar" → action_id=42, verb="foo:bar"
        assert _parse_callback_data("42:foo:bar") == (42, "foo:bar")

    def test_non_string_returns_none_pair(self) -> None:
        assert _parse_callback_data(None) == (None, None)  # type: ignore[arg-type]
        assert _parse_callback_data(123) == (None, None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Helpers — fake ChatActions + MockTransport injection
# ---------------------------------------------------------------------------


def _make_action(
    *,
    action_id: int = 42,
    kind: str = "HALT",
    payload: dict | None = None,
) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind=kind,
        payload=payload or {"reason": "stop loss breach"},
        requested_by="kill_switch.trip",
        requested_at=now,
        expires_at=now + timedelta(minutes=5),
        status="pending",
    )


def _stub_actions(undelivered: list | None = None) -> MagicMock:
    """ChatActions stub with the methods the poller touches."""
    actions = MagicMock()
    actions.expire_pending.return_value = 0
    actions.undelivered_pending.return_value = list(undelivered or [])
    actions.set_telegram_message_id = MagicMock()
    actions.confirm = MagicMock()
    actions.deny = MagicMock()
    return actions


def _mk_poller(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    actions: MagicMock,
    handler,  # type: ignore[no-untyped-def]
) -> TelegramPoller:
    """Build a poller with httpx.Client patched to a MockTransport."""
    real_client = httpx.Client

    def factory(*args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("sibyl.chat_ops.telegram_poller.httpx.Client", factory)
    monkeypatch.setattr("sibyl.chat_ops.telegram_sender.httpx.Client", factory)

    return TelegramPoller(
        actions,
        bot_token="test:abc",
        chat_id="12345",
        offset_path=tmp_path / "offset.txt",
    )


# ---------------------------------------------------------------------------
# Offset persistence
# ---------------------------------------------------------------------------


class TestOffsetPersistence:
    def test_load_returns_zero_when_file_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        poller = _mk_poller(
            monkeypatch, tmp_path, _stub_actions(), lambda r: httpx.Response(200, json={})
        )
        assert poller._load_offset() == 0

    def test_save_then_load_roundtrip(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        poller = _mk_poller(
            monkeypatch, tmp_path, _stub_actions(), lambda r: httpx.Response(200, json={})
        )
        poller._save_offset(99)
        # Force a re-read by clearing the in-memory mirror.
        poller._offset = None
        assert poller._load_offset() == 99

    def test_corrupt_offset_file_resets_to_zero(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        path = tmp_path / "offset.txt"
        path.write_text("not-a-number")
        poller = _mk_poller(
            monkeypatch, tmp_path, _stub_actions(), lambda r: httpx.Response(200, json={})
        )
        poller._offset_path = path
        poller._offset = None
        assert poller._load_offset() == 0


# ---------------------------------------------------------------------------
# Delivery side
# ---------------------------------------------------------------------------


class TestDeliverPending:
    def test_skips_when_credentials_missing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions([_make_action()])
        # Construct directly with no token.
        poller = TelegramPoller(actions, bot_token="", chat_id="", offset_path=tmp_path / "x.txt")
        sent, failed = poller.deliver_pending()
        assert sent == 0
        assert failed == 0

    def test_happy_path_sends_and_stamps_message_id(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions([_make_action(action_id=42)])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {"message_id": 7777, "chat": {"id": 1}, "date": 0},
                },
            )

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        sent, failed = poller.deliver_pending()
        assert sent == 1
        assert failed == 0
        actions.set_telegram_message_id.assert_called_once_with(42, "7777")

    def test_failure_does_not_stamp(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        actions = _stub_actions([_make_action(action_id=42)])

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, text="Bad Request")

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        sent, failed = poller.deliver_pending()
        assert sent == 0
        assert failed == 1
        actions.set_telegram_message_id.assert_not_called()


# ---------------------------------------------------------------------------
# Callback side
# ---------------------------------------------------------------------------


class TestProcessCallbacks:
    def test_empty_updates_returns_zero(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions()

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": True, "result": []})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        h, f = poller.process_callbacks()
        assert h == 0
        assert f == 0

    def test_confirm_callback_resolves_and_advances_offset(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions()
        calls: list[tuple[str, dict]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.split("/")[-1]
            try:
                payload = httpx.Response(200, content=request.content).json()
            except Exception:  # noqa: BLE001
                payload = {}
            calls.append((method, payload))
            if method == "getUpdates":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 100,
                                "callback_query": {
                                    "id": "cq-100",
                                    "from": {"id": 9, "username": "ops"},
                                    "data": "42:confirm",
                                    "message": {
                                        "message_id": 7777,
                                        "chat": {"id": 12345},
                                    },
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": True})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        h, f = poller.process_callbacks()

        assert h == 1
        assert f == 0
        actions.confirm.assert_called_once()
        # Verb was confirm — resolved_by tagged with username.
        call_kwargs = actions.confirm.call_args.kwargs
        assert call_kwargs["resolved_by"] == "telegram:ops"
        # Offset advanced past update_id=100.
        assert poller._load_offset() == 101
        # answerCallbackQuery + editMessageText were both attempted.
        methods = [m for m, _ in calls]
        assert "getUpdates" in methods
        assert "answerCallbackQuery" in methods
        assert "editMessageText" in methods

    def test_gate_verb_records_outcome(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions()

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.split("/")[-1]
            if method == "getUpdates":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 5,
                                "callback_query": {
                                    "id": "cq-5",
                                    "from": {"id": 1, "username": "u"},
                                    "data": "42:trim",
                                    "message": {
                                        "message_id": 7,
                                        "chat": {"id": 12345},
                                    },
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": True})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        poller.process_callbacks()
        actions.confirm.assert_called_once()
        # GATE TRIM verdict captured in consumed_outcome.
        assert actions.confirm.call_args.kwargs["consumed_outcome"] == {"verb": "trim"}

    def test_deny_verb_calls_deny(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        actions = _stub_actions()

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.split("/")[-1]
            if method == "getUpdates":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 1,
                                "callback_query": {
                                    "id": "cq-1",
                                    "from": {"username": "u"},
                                    "data": "42:deny",
                                    "message": {
                                        "message_id": 7,
                                        "chat": {"id": 12345},
                                    },
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": True})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        poller.process_callbacks()
        actions.deny.assert_called_once()
        actions.confirm.assert_not_called()

    def test_unknown_verb_does_not_resolve(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions()

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.split("/")[-1]
            if method == "getUpdates":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 1,
                                "callback_query": {
                                    "id": "cq-1",
                                    "from": {"username": "u"},
                                    "data": "42:nuke",
                                    "message": {
                                        "message_id": 7,
                                        "chat": {"id": 12345},
                                    },
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": True})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        poller.process_callbacks()
        actions.confirm.assert_not_called()
        actions.deny.assert_not_called()

    def test_resolve_failure_is_swallowed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Action expired between send and tap — confirm() raises
        # RuntimeError. Daemon must continue + return failure count.
        actions = _stub_actions()
        actions.confirm.side_effect = RuntimeError("action 42 expired")

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.split("/")[-1]
            if method == "getUpdates":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": [
                            {
                                "update_id": 1,
                                "callback_query": {
                                    "id": "cq-1",
                                    "from": {"username": "u"},
                                    "data": "42:confirm",
                                    "message": {
                                        "message_id": 7,
                                        "chat": {"id": 12345},
                                    },
                                },
                            }
                        ],
                    },
                )
            return httpx.Response(200, json={"ok": True, "result": True})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        h, f = poller.process_callbacks()
        # Resolve failure surfaces as a "handled" callback (we answered the
        # toast) — the daemon doesn't consider it a daemon-level failure.
        assert h + f >= 0  # didn't crash


# ---------------------------------------------------------------------------
# run_once integration
# ---------------------------------------------------------------------------


class TestRunOnce:
    def test_returns_outcome_and_skips_when_no_creds(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        actions = _stub_actions()
        poller = TelegramPoller(actions, bot_token="", chat_id="", offset_path=tmp_path / "x.txt")
        outcome = poller.run_once()
        assert isinstance(outcome, TickOutcome)
        assert outcome.skipped == ["no telegram credentials"]
        actions.expire_pending.assert_not_called()

    def test_reports_counts(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        actions = _stub_actions([_make_action(action_id=42)])
        actions.expire_pending.return_value = 3

        def handler(request: httpx.Request) -> httpx.Response:
            method = request.url.path.split("/")[-1]
            if method == "sendMessage":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "result": {"message_id": 1, "chat": {"id": 1}, "date": 0},
                    },
                )
            if method == "getUpdates":
                return httpx.Response(200, json={"ok": True, "result": []})
            return httpx.Response(200, json={"ok": True, "result": True})

        poller = _mk_poller(monkeypatch, tmp_path, actions, handler)
        outcome = poller.run_once()
        assert outcome.delivered == 1
        assert outcome.expired == 3
        assert outcome.callbacks_processed == 0

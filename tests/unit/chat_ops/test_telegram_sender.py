"""Tests for chat_ops.telegram_sender — themed inline-keyboard delivery."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from sibyl.chat_ops.actions import ChatAction
from sibyl.chat_ops.telegram_sender import (
    KIND_KEYBOARDS,
    Button,
    SendResult,
    build_inline_keyboard,
    keyboard_for_kind,
    render_action_body,
    send_telegram_with_inline_kb,
)
from sibyl.chat_ops.themes import ALERT, BLOOMBERG, get_theme

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _action(
    *,
    action_id: int = 42,
    kind: str = "HALT",
    payload: dict | None = None,
    requested_by: str = "operator@example",
) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind=kind,
        payload=payload or {"reason": "stop loss breach"},
        requested_by=requested_by,
        requested_at=now,
        expires_at=now + timedelta(minutes=5),
        status="pending",
    )


# ---------------------------------------------------------------------------
# Keyboard layouts
# ---------------------------------------------------------------------------


class TestKeyboardLayouts:
    def test_each_known_kind_has_layout(self) -> None:
        # Every VALID_KINDS member should have a default layout — except
        # we only need to assert the ones we explicitly designed.
        for kind in ("HALT", "TRADE", "GATE", "PROMOTE", "DEPRECATE"):
            rows = KIND_KEYBOARDS[kind]
            assert rows, f"{kind} has empty layout"
            for row in rows:
                assert all(isinstance(b, Button) for b in row)

    def test_pr_keyboard_merge_close_maps_to_confirm_deny(self) -> None:
        # Autonomous dev loop: Merge→confirm, Close→deny so the existing
        # poller verb-routing handles it with no poller change.
        rows = keyboard_for_kind("PR")
        verbs = {b.verb for row in rows for b in row}
        assert verbs == {"confirm", "deny"}
        labels = {b.text for row in rows for b in row}
        assert any("Merge" in t for t in labels)
        assert any("Close" in t for t in labels)

    def test_unknown_kind_falls_back_to_confirm_deny(self) -> None:
        rows = keyboard_for_kind("UNKNOWN_KIND")
        verbs = [b.verb for row in rows for b in row]
        assert "confirm" in verbs
        assert "deny" in verbs

    def test_halt_keyboard_is_two_button_row(self) -> None:
        rows = keyboard_for_kind("HALT")
        assert len(rows) == 1
        assert len(rows[0]) == 2

    def test_gate_keyboard_is_2x2_grid(self) -> None:
        # Festina HOLD/WATCH/TRIM/EXIT — 2x2 layout.
        rows = keyboard_for_kind("GATE")
        assert len(rows) == 2
        verbs = {b.verb for row in rows for b in row}
        assert verbs == {"hold", "watch", "trim", "exit"}


class TestBuildInlineKeyboard:
    def test_callback_data_encodes_action_id_and_verb(self) -> None:
        kb = build_inline_keyboard(action_id=42, kind="HALT")
        rows = kb["inline_keyboard"]
        flat = [btn for row in rows for btn in row]
        assert {b["callback_data"] for b in flat} == {"42:confirm", "42:deny"}

    def test_payload_is_json_serializable(self) -> None:
        kb = build_inline_keyboard(action_id=7, kind="GATE")
        # Telegram requires JSON-serializable reply_markup; round-trip
        # to catch accidental dataclass leakage.
        round_tripped = json.loads(json.dumps(kb))
        assert round_tripped == kb

    def test_callback_data_within_telegram_64_byte_limit(self) -> None:
        # Telegram caps callback_data at 64 bytes; we use "<id>:<verb>"
        # — even with a 10-digit action_id and a 12-char verb that's
        # well under.
        kb = build_inline_keyboard(action_id=9_999_999_999, kind="GATE")
        for row in kb["inline_keyboard"]:
            for btn in row:
                assert len(btn["callback_data"].encode("utf-8")) <= 64


# ---------------------------------------------------------------------------
# Body rendering
# ---------------------------------------------------------------------------


class TestRenderActionBody:
    def test_includes_kind_and_id_in_header(self) -> None:
        body = render_action_body(_action(kind="HALT", action_id=42), BLOOMBERG)
        assert "HALT #42" in body

    def test_includes_payload_keys_as_bullets(self) -> None:
        action = _action(payload={"reason": "drawdown 3.2%", "strategy": "momo_v3"})
        body = render_action_body(action, BLOOMBERG)
        assert "reason" in body
        assert "strategy" in body
        assert "drawdown" in body
        assert "momo_v3" in body

    def test_payload_truncates_long_strings(self) -> None:
        # Don't blow past Telegram's 4096-char limit on a single
        # pathologically-long payload value.
        long_value = "x" * 500
        body = render_action_body(_action(payload={"diag": long_value}), BLOOMBERG)
        # Truncated to 200 chars + "…" marker.
        assert "…" in body
        assert "x" * 500 not in body

    def test_alert_theme_escapes_payload_special_chars(self) -> None:
        # MarkdownV2 reserves ``-`` ``.`` ``!`` etc. — escape_input must
        # be applied via render_action_body for alert theme.
        action = _action(payload={"reason": "PnL -$17.12 (warn!)"})
        body = render_action_body(action, ALERT)
        # Code spans are preserved; the dynamic value is escaped.
        assert r"\-" in body
        assert r"\." in body
        assert r"\!" in body


# ---------------------------------------------------------------------------
# send_telegram_with_inline_kb — HTTP layer
# ---------------------------------------------------------------------------


def _ok_response(message_id: int = 1234) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "ok": True,
            "result": {"message_id": message_id, "chat": {"id": 1}, "date": 0},
        },
    )


@pytest.fixture
def env_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test:abc")
    monkeypatch.setenv("TELEGRAM_USER_ID", "12345")


@pytest.fixture
def env_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_USER_ID", raising=False)


def _patch_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler,  # type: ignore[no-untyped-def]
) -> dict:
    """Install a MockTransport on httpx.Client. Returns a dict captured by ref."""
    captured: dict = {}
    real_client = httpx.Client

    def factory(*args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["transport"] = httpx.MockTransport(handler)
        client = real_client(*args, **kwargs)
        captured["client"] = client
        return client

    monkeypatch.setattr("sibyl.chat_ops.telegram_sender.httpx.Client", factory)
    return captured


class TestSendTelegram:
    def test_returns_error_when_token_missing(self, env_clear) -> None:
        result = send_telegram_with_inline_kb(_action())
        assert isinstance(result, SendResult)
        assert result.ok is False
        assert "TELEGRAM_BOT_TOKEN" in (result.error or "")

    def test_returns_error_when_chat_id_missing(self, monkeypatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.delenv("TELEGRAM_USER_ID", raising=False)
        result = send_telegram_with_inline_kb(_action())
        assert result.ok is False
        assert "TELEGRAM_USER_ID" in (result.error or "")

    def test_happy_path_returns_message_id(self, env_set, monkeypatch) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = request.content.decode()
            return _ok_response(message_id=99)

        _patch_transport(monkeypatch, handler)

        result = send_telegram_with_inline_kb(_action(action_id=42))
        assert result.ok is True
        assert result.message_id == 99
        # URL embeds the bot token.
        assert "/bottest:abc/sendMessage" in captured["url"]
        # Body has chat_id, text, reply_markup.
        assert "chat_id=12345" in captured["body"]
        assert "reply_markup" in captured["body"]

    def test_halt_default_theme_is_alert(self, env_set, monkeypatch) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = request.content.decode()
            return _ok_response()

        _patch_transport(monkeypatch, handler)
        send_telegram_with_inline_kb(_action(kind="HALT"))
        # Alert theme uses MarkdownV2 + 🚨 prefix.
        assert "MarkdownV2" in captured["body"]
        # The siren is URL-encoded in form data; check the percent form.
        assert "%F0%9F%9A%A8" in captured["body"] or "🚨" in captured["body"]

    def test_non_halt_default_theme_is_bloomberg(self, env_set, monkeypatch) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = request.content.decode()
            return _ok_response()

        _patch_transport(monkeypatch, handler)
        send_telegram_with_inline_kb(_action(kind="TRADE"))
        # Bloomberg uses Markdown (v1), not MarkdownV2.
        assert "parse_mode=Markdown&" in captured["body"] + "&"
        # Should NOT contain MarkdownV2.
        assert "MarkdownV2" not in captured["body"]

    def test_explicit_theme_override_wins(self, env_set, monkeypatch) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["body"] = request.content.decode()
            return _ok_response()

        _patch_transport(monkeypatch, handler)
        send_telegram_with_inline_kb(_action(kind="HALT"), theme="compact")
        # Compact has parse_mode="" → field omitted entirely.
        assert "parse_mode" not in captured["body"]

    def test_telegram_4xx_returns_error(self, env_set, monkeypatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(400, text="Bad Request: chat not found")

        _patch_transport(monkeypatch, handler)
        result = send_telegram_with_inline_kb(_action())
        assert result.ok is False
        assert "http 400" in (result.error or "")

    def test_telegram_ok_false_returns_error(self, env_set, monkeypatch) -> None:
        # 200 OK but body says ok=false — Telegram's "soft" failure mode.
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"ok": False, "description": "rate limited"})

        _patch_transport(monkeypatch, handler)
        result = send_telegram_with_inline_kb(_action())
        assert result.ok is False
        assert "rate limited" in (result.error or "")

    def test_transport_error_returns_error_no_raise(self, env_set, monkeypatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("network down")

        _patch_transport(monkeypatch, handler)
        # Must not raise — best-effort delivery contract.
        result = send_telegram_with_inline_kb(_action())
        assert result.ok is False
        assert "transport" in (result.error or "")

    def test_explicit_token_overrides_env(self, env_set, monkeypatch) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            return _ok_response()

        _patch_transport(monkeypatch, handler)
        send_telegram_with_inline_kb(_action(), bot_token="explicit:xyz")
        # URL uses the explicit token, not the env one.
        assert "/botexplicit:xyz/" in captured["url"]
        assert "test:abc" not in captured["url"]


# ---------------------------------------------------------------------------
# Theme integration smoke
# ---------------------------------------------------------------------------


class TestThemeIntegration:
    def test_render_with_each_theme_does_not_crash(self) -> None:
        # 5 themes × 5 kinds = 25 combinations. Just make sure none of
        # them throw during composition (regression guard for new
        # themes added later).
        for theme_name in ("bloomberg", "alert", "digest", "compact", "html"):
            th = get_theme(theme_name)
            for kind in ("HALT", "TRADE", "GATE", "PROMOTE", "DEPRECATE"):
                body = render_action_body(_action(kind=kind), th)
                assert body  # non-empty
                kb = build_inline_keyboard(7, kind)
                assert kb["inline_keyboard"]  # has buttons


class TestTokenChatResolution:
    """Token/chat-id resolution incl. the OpenClaw config fallback (the
    source of truth on gmk — token is in ~/.openclaw/openclaw.json, not
    /etc/sibyl/env)."""

    def _openclaw(self, tmp_path, monkeypatch, body: dict) -> None:
        import json as _json

        cfg = tmp_path / "openclaw.json"
        cfg.write_text(_json.dumps(body))
        monkeypatch.setattr("sibyl.chat_ops.telegram_sender._OPENCLAW_CONFIG", str(cfg))

    def test_token_env_wins_over_openclaw(self, tmp_path, monkeypatch) -> None:
        from sibyl.chat_ops import telegram_sender as ts

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-tok")
        self._openclaw(tmp_path, monkeypatch, {"channels": {"telegram": {"botToken": "oc-tok"}}})
        assert ts._resolve_token(None) == "env-tok"

    def test_token_falls_back_to_openclaw(self, tmp_path, monkeypatch) -> None:
        from sibyl.chat_ops import telegram_sender as ts

        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        self._openclaw(tmp_path, monkeypatch, {"channels": {"telegram": {"botToken": "oc-tok"}}})
        assert ts._resolve_token(None) == "oc-tok"

    def test_token_explicit_wins(self, tmp_path, monkeypatch) -> None:
        from sibyl.chat_ops import telegram_sender as ts

        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "env-tok")
        assert ts._resolve_token("explicit") == "explicit"

    def test_chat_id_falls_back_to_openclaw_allowfrom(self, tmp_path, monkeypatch) -> None:
        from sibyl.chat_ops import telegram_sender as ts

        monkeypatch.delenv("TELEGRAM_USER_ID", raising=False)
        monkeypatch.delenv("SIBYL_TELEGRAM_USER_ID", raising=False)
        self._openclaw(
            tmp_path, monkeypatch, {"channels": {"telegram": {"allowFrom": ["5528870359"]}}}
        )
        assert ts._resolve_chat_id(None) == "5528870359"

    def test_chat_id_env_wins(self, tmp_path, monkeypatch) -> None:
        from sibyl.chat_ops import telegram_sender as ts

        monkeypatch.setenv("TELEGRAM_USER_ID", "111")
        self._openclaw(tmp_path, monkeypatch, {"channels": {"telegram": {"allowFrom": ["999"]}}})
        assert ts._resolve_chat_id(None) == "111"

    def test_missing_openclaw_config_is_failsoft(self, tmp_path, monkeypatch) -> None:
        from sibyl.chat_ops import telegram_sender as ts

        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.setattr(
            "sibyl.chat_ops.telegram_sender._OPENCLAW_CONFIG", str(tmp_path / "nope.json")
        )
        assert ts._resolve_token(None) is None
        assert ts._openclaw_telegram() == {}

    def test_openclaw_fallback_neutralized_by_default(self) -> None:
        """Regression — 2026-06-03 red main (PR #674).

        The self-hosted CI runners carry a real ``~/.openclaw/openclaw.json``.
        A guard test that only ``delenv("TELEGRAM_BOT_TOKEN")`` then asserts a
        "missing token" error used to fall through to that file, resolve a live
        token, skip the guard, and dispatch a real POST — which ``--disable-socket``
        turned into a SocketBlockedError. The root conftest autouse scrubber now
        repoints ``_OPENCLAW_CONFIG`` at a guaranteed-absent path so "no env
        token" genuinely means "no token". This test does NOT touch the attr —
        it asserts the *ambient* (fixture-provided) state, so it fails on any
        machine where the fallback is reachable.
        """
        import os

        from sibyl.chat_ops import telegram_sender as ts

        assert not os.path.exists(ts._OPENCLAW_CONFIG)
        # env scrubber removed TELEGRAM_*; file fallback is neutralized → no leak.
        assert ts._openclaw_telegram() == {}
        assert ts._resolve_token(None) is None
        assert ts._resolve_chat_id(None) is None

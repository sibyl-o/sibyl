"""Tests for chat_ops.chat_bg — background / theme deep-links."""

from __future__ import annotations

import httpx
import pytest

from sibyl.chat_ops.chat_bg import (
    CURATED_SLUGS,
    background_link,
    render_link_message,
    send_background_message,
)

# ---------------------------------------------------------------------------
# Deep-link composition
# ---------------------------------------------------------------------------


class TestBackgroundLink:
    def test_bg_kind_emits_addbg_and_t_me_pair(self) -> None:
        tg, web = background_link("dark-night", kind="bg")
        assert tg == "tg://bg?slug=dark-night"
        assert web == "https://t.me/bg/dark-night"

    def test_theme_kind_emits_addtheme_and_t_me_pair(self) -> None:
        tg, web = background_link("cobalt", kind="theme")
        assert tg == "tg://addtheme?slug=cobalt"
        assert web == "https://t.me/addtheme/cobalt"

    def test_default_kind_is_bg(self) -> None:
        tg, _ = background_link("X")
        assert tg.startswith("tg://bg")

    def test_empty_slug_rejected(self) -> None:
        with pytest.raises(ValueError, match="slug"):
            background_link("", kind="bg")

    def test_invalid_kind_rejected(self) -> None:
        with pytest.raises(ValueError, match="kind"):
            background_link("X", kind="bogus")  # type: ignore[arg-type]


class TestCuratedSlugs:
    def test_has_at_least_one_bg_and_one_theme(self) -> None:
        kinds = {c.kind for c in CURATED_SLUGS.values()}
        assert "bg" in kinds
        assert "theme" in kinds

    def test_all_aliases_have_descriptions(self) -> None:
        for alias, curated in CURATED_SLUGS.items():
            assert curated.description, f"{alias} missing description"
            assert curated.slug, f"{alias} missing slug"


class TestRenderLinkMessage:
    def test_text_includes_slug_and_universal_link(self) -> None:
        text, kb = render_link_message("dark-night", kind="bg")
        assert "dark-night" in text
        assert "tg://bg?slug=dark-night" in text

    def test_keyboard_has_url_button_to_universal_link(self) -> None:
        _, kb = render_link_message("cobalt", kind="theme")
        rows = kb["inline_keyboard"]
        assert len(rows) == 1
        assert len(rows[0]) == 1
        btn = rows[0][0]
        # ``url`` (not ``callback_data``) — Telegram opens it natively.
        assert btn["url"] == "https://t.me/addtheme/cobalt"
        assert "Apply theme" in btn["text"]

    def test_bg_kind_button_label(self) -> None:
        _, kb = render_link_message("X", kind="bg")
        btn = kb["inline_keyboard"][0][0]
        assert "background" in btn["text"].lower()


# ---------------------------------------------------------------------------
# Send wrapper
# ---------------------------------------------------------------------------


def _patch_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler,  # type: ignore[no-untyped-def]
) -> None:
    real_client = httpx.Client

    def factory(*args, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr("sibyl.chat_ops.chat_bg.httpx.Client", factory)


class TestSendBackgroundMessage:
    def test_no_token_returns_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        result = send_background_message("X", chat_id="1")
        assert result.ok is False
        assert "TOKEN" in (result.error or "")

    def test_no_chat_id_returns_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
        monkeypatch.delenv("TELEGRAM_USER_ID", raising=False)
        result = send_background_message("X")
        assert result.ok is False
        assert "USER_ID" in (result.error or "")

    def test_happy_path(self, monkeypatch: pytest.MonkeyPatch) -> None:
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["body"] = request.content.decode()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {"message_id": 99, "chat": {"id": 1}, "date": 0},
                },
            )

        _patch_transport(monkeypatch, handler)
        result = send_background_message("dark-night", kind="bg", bot_token="tok", chat_id="12345")
        assert result.ok is True
        assert result.message_id == 99
        # Body has the apply-link in the keyboard. Form-encoded so the
        # URL is percent-escaped — match the encoded form.
        assert "https%3A%2F%2Ft.me%2Fbg%2Fdark-night" in captured["body"]

    def test_transport_error_returns_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        _patch_transport(monkeypatch, handler)
        result = send_background_message("X", bot_token="tok", chat_id="1")
        assert result.ok is False
        assert "transport" in (result.error or "")

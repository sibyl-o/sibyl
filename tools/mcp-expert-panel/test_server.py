"""Unit tests for the expert-panel MCP server's pure helpers + streaming client.

Run self-contained (the repo venv does not carry `mcp`):

    uv run --directory tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q

Network-free: streaming paths are exercised through httpx.MockTransport with a
fake SSE wire, so the real client/parse/accumulate code runs end-to-end.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import server

# ---------------------------------------------------------------------------
# _exc_str — blank str(exc) (httpx timeout classes) must never render blank
# ---------------------------------------------------------------------------


def test_exc_str_blank_message_shows_type_name():
    assert server._exc_str(httpx.ReadTimeout("")) == "ReadTimeout"


def test_exc_str_message_shows_type_and_message():
    assert server._exc_str(ValueError("boom")) == "ValueError: boom"


# ---------------------------------------------------------------------------
# _error_payload_message — provider error bodies, incl. Mistral's shapes
# ---------------------------------------------------------------------------


def test_error_payload_openai_style_dict():
    assert server._error_payload_message({"error": {"message": "quota exceeded"}}) == (
        "quota exceeded"
    )


def test_error_payload_error_as_string():
    assert server._error_payload_message({"error": "rate limited"}) == "rate limited"


def test_error_payload_mistral_401_detail():
    # api.mistral.ai auth failures: {"detail": "Unauthorized"} — no "error" key at all.
    assert server._error_payload_message({"detail": "Unauthorized"}) == "Unauthorized"


def test_error_payload_mistral_object_error():
    # Mistral capacity errors: {"object": "error", "message": "...", "type": "..."}
    body = {"object": "error", "message": "Service tier capacity exceeded", "type": "x"}
    assert server._error_payload_message(body) == "Service tier capacity exceeded"


def test_error_payload_none_for_normal_response():
    assert server._error_payload_message({"choices": [{"message": {"content": "hi"}}]}) is None


def test_error_payload_none_for_empty_dict():
    assert server._error_payload_message({}) is None


# ---------------------------------------------------------------------------
# _parse_sse_data — one SSE line -> dict chunk | DONE sentinel | None
# ---------------------------------------------------------------------------


def test_parse_sse_data_json_chunk():
    assert server._parse_sse_data('data: {"a": 1}') == {"a": 1}


def test_parse_sse_data_done_sentinel():
    assert server._parse_sse_data("data: [DONE]") is server._SSE_DONE


def test_parse_sse_data_ignores_blank_comment_event_lines():
    assert server._parse_sse_data("") is None
    assert server._parse_sse_data(": keep-alive") is None
    assert server._parse_sse_data("event: ping") is None


def test_parse_sse_data_ignores_malformed_json():
    assert server._parse_sse_data("data: {oops") is None


# ---------------------------------------------------------------------------
# _delta_text — extract answer text + finish_reason from one stream chunk
# ---------------------------------------------------------------------------


def _chunk(delta: dict, finish=None) -> dict:
    return {"choices": [{"delta": delta, "finish_reason": finish}]}


def test_delta_text_plain_string_content():
    assert server._delta_text(_chunk({"content": "hi"})) == ("hi", None)


def test_delta_text_typed_blocks_keep_only_text():
    # Mistral reasoning models stream content as typed blocks — drop thinking, keep text.
    blocks = [{"type": "thinking", "thinking": ["..."]}, {"type": "text", "text": "ans"}]
    assert server._delta_text(_chunk({"content": blocks})) == ("ans", None)


def test_delta_text_reasoning_content_is_ignored():
    # DeepSeek/GLM/Kimi/Grok stream thinking via delta.reasoning_content — not answer text.
    assert server._delta_text(_chunk({"reasoning_content": "mulling"})) == ("", None)


def test_delta_text_finish_reason_captured():
    assert server._delta_text(_chunk({}, finish="stop")) == ("", "stop")


def test_delta_text_empty_or_missing_choices():
    assert server._delta_text({"choices": []}) == ("", None)
    assert server._delta_text({"usage": {"total_tokens": 5}}) == ("", None)


# ---------------------------------------------------------------------------
# Reasoning-effort gates — #1431 bumped the defaults but not the gates
# ---------------------------------------------------------------------------


def test_grok_extra_45_gets_reasoning_effort():
    # grok-4.5 verified live 2026-07-23: accepts reasoning_effort (absent => "low").
    assert server._grok_extra("grok-4.5", "max") == {"reasoning_effort": "high"}


def test_grok_extra_43_still_gated_in():
    assert server._grok_extra("grok-4.3", "medium") == {"reasoning_effort": "medium"}


def test_grok_extra_off_and_unverified_models_send_nothing():
    assert server._grok_extra("grok-4.5", "off") is None
    assert server._grok_extra("grok-3", "max") is None


def test_mistral_extra_2604_gets_reasoning_effort():
    assert server._mistral_extra("mistral-medium-2604", "max") == {"reasoning_effort": "high"}


def test_mistral_extra_medium_3_5_still_gated_in():
    assert server._mistral_extra("mistral-medium-3-5", "high") == {"reasoning_effort": "high"}


def test_mistral_extra_non_medium_and_off_send_nothing():
    assert server._mistral_extra("mistral-large-2", "max") is None
    assert server._mistral_extra("mistral-medium-2604", "off") is None


# ---------------------------------------------------------------------------
# _chat_compat_respond — real client code over a fake SSE wire
# ---------------------------------------------------------------------------


def _sse_bytes(*events: str) -> bytes:
    return b"".join(f"data: {e}\n\n".encode() for e in events)


def _install_transport(monkeypatch, handler):
    """Route server.py's AsyncClient through a MockTransport, keeping other kwargs."""
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(**kw):
        kw.pop("transport", None)
        return real(transport=transport, **kw)

    monkeypatch.setattr(server.httpx, "AsyncClient", factory)


def _call(**overrides) -> str:
    kwargs = dict(
        label="Kimi",
        base="https://api.moonshot.ai/v1",
        key_env="MOONSHOT_API_KEY",
        system="",
        prompt="hi",
        model="kimi-k3",
    )
    kwargs.update(overrides)
    return asyncio.run(server._chat_compat_respond(**kwargs))


@pytest.fixture(autouse=True)
def _fake_key(monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "test-key")


def test_stream_happy_path_accumulates_deltas(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["stream"] is True
        events = [
            json.dumps(_chunk({"reasoning_content": "hmm"})),
            json.dumps(_chunk({"content": "Hello"})),
            json.dumps(_chunk({"content": " world"}, finish="stop")),
            "[DONE]",
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "Hello world"


def test_stream_http_401_detail_reads_as_auth_error(monkeypatch):
    # The exact failure that masqueraded as "Unexpected Mistral response" 63 times.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Unauthorized"})

    _install_transport(monkeypatch, handler)
    out = _call(label="Mistral", model="mistral-medium-2604")
    assert out == "[ERROR] Mistral (mistral-medium-2604) HTTP 401: Unauthorized"


def test_stream_mid_stream_error_chunk_surfaces(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps({"error": {"message": "account suspended"}})]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) account suspended"


def test_stream_empty_content_reports_finish_reason(monkeypatch):
    # Thinking eats the whole max_tokens budget -> content empty, finish_reason=length.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [
            json.dumps(_chunk({"reasoning_content": "endless thinking"})),
            json.dumps(_chunk({}, finish="length")),
            "[DONE]",
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) empty content (finish_reason=length)"


def test_stream_disconnect_after_partial_returns_partial_with_warning(monkeypatch):
    class DyingStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes(json.dumps(_chunk({"content": "partial answer"})))
            raise httpx.RemoteProtocolError("peer closed connection")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=DyingStream()
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("partial answer")
    assert "[WARN] Kimi (kimi-k3) stream interrupted: RemoteProtocolError" in out


def test_stream_disconnect_before_any_content_is_error_with_exc_type(monkeypatch):
    class DeadStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            raise httpx.ReadTimeout("")
            yield b""  # pragma: no cover

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=DeadStream()
        )

    _install_transport(monkeypatch, handler)
    # The old blank "request failed: " must now name the exception class.
    assert _call() == "[ERROR] Kimi (kimi-k3) request failed: ReadTimeout"


def test_missing_key_short_circuits(monkeypatch):
    monkeypatch.delenv("MOONSHOT_API_KEY", raising=False)
    assert _call() == "[ERROR] MOONSHOT_API_KEY not set"

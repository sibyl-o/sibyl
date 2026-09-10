"""Unit tests for the expert-panel MCP server's pure helpers + streaming client.

Run self-contained (the repo venv does not carry `mcp`):

    uv run --directory tools/mcp-expert-panel --with pytest python -m pytest test_server.py -q

Network-free: streaming paths are exercised through httpx.MockTransport with a
fake SSE wire, so the real client/parse/accumulate code runs end-to-end.
"""

from __future__ import annotations

import asyncio
import json
import pathlib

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


# ---------------------------------------------------------------------------
# Panel-review hardening (2026-07-23 review of this diff)
# ---------------------------------------------------------------------------


def test_error_payload_bypasses_chunks_with_choices():
    # A content chunk carrying stray top-level metadata (e.g. "detail") must NOT be
    # classified as an error — that would kill a healthy stream mid-flight.
    chunk = {"choices": [{"delta": {"content": "hi"}}], "detail": "trace-id-abc"}
    assert server._error_payload_message(chunk) is None


def test_error_payload_null_message_not_rendered_as_None():
    out = server._error_payload_message({"error": {"message": None}})
    assert out != "None"


def test_default_models_pass_reasoning_gates():
    # The #1431 regression detector: bumping a default model MUST keep the effort gate
    # open, or the leg silently degrades (Grok absent => "low"). This test fails loudly
    # at the moment of the bump instead.
    assert server._grok_extra(server.GROK_DEFAULT, "max") is not None
    assert server._mistral_extra(server.MISTRAL_DEFAULT, "max") is not None


def test_delta_text_null_text_block_is_safe():
    # {"type": "text", "text": null} must not TypeError the join (one malformed chunk
    # must not kill the leg).
    blocks = [{"type": "text", "text": None}, {"type": "text", "text": "ok"}]
    assert server._delta_text(_chunk({"content": blocks})) == ("ok", None)


def test_stream_mid_stream_error_after_partial_keeps_partial(monkeypatch):
    # Same policy as disconnect: paid-for tokens are returned, flagged — not discarded.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [
            json.dumps(_chunk({"content": "half an answer"})),
            json.dumps({"error": {"message": "capacity exceeded"}}),
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("half an answer")
    assert "[WARN] Kimi (kimi-k3) stream error after partial content: capacity exceeded" in out


def test_stream_length_truncation_with_content_warns(monkeypatch):
    # finish_reason=length with text = a truncated answer; must not look complete.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [
            json.dumps(_chunk({"content": "truncated ans"}, finish="length")),
            "[DONE]",
        ]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("truncated ans")
    assert "[WARN] Kimi (kimi-k3) truncated: finish_reason=length" in out


def test_stream_eof_without_done_or_finish_warns(monkeypatch):
    # Clean TCP FIN mid-stream (no exception, no [DONE], no finish_reason) must not
    # return a truncated answer indistinguishable from a complete one.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "cut off"}))]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("cut off")
    assert "[WARN] Kimi (kimi-k3) stream ended without finish_reason" in out


def test_stream_finish_reason_without_done_is_complete(monkeypatch):
    # finish_reason present but no [DONE] frame = legitimate end, no warning.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "full answer"}, finish="stop"))]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "full answer"


def test_stream_redirect_status_is_error_not_empty_content(monkeypatch):
    # httpx does not follow redirects by default: a 301 would otherwise stream the
    # redirect body and end as a misleading "empty content".
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "https://elsewhere"}, text="moved")

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) HTTP 301: moved"


def test_stream_http_error_empty_body_not_blank(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"")

    _install_transport(monkeypatch, handler)
    assert _call() == "[ERROR] Kimi (kimi-k3) HTTP 502: (empty response body)"


def test_error_payload_error_key_wins_even_with_choices():
    # DeepSeek pass-2: an explicit error envelope is unambiguous — must be detected even
    # if the frame also carries a choices array.
    frame = {"choices": [{"delta": {}}], "error": {"message": "boom"}}
    assert server._error_payload_message(frame) == "boom"


def test_error_payload_usage_tail_with_stray_detail_is_not_error():
    # Kimi pass-2: usage tails have choices: [] (falsy but PRESENT) — a stray trace
    # "detail" on one must not classify as a mid-stream error.
    frame = {"choices": [], "usage": {"total_tokens": 42}, "detail": "trace-id"}
    assert server._error_payload_message(frame) is None


def test_stream_tool_calls_finish_is_clean(monkeypatch):
    # GLM/Kimi pass-2: tool_calls/end_turn are legitimate completions — WARN only on
    # positive truncation evidence (length/max_tokens/content_filter).
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "done"}, finish="tool_calls")), "[DONE]"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "done"


def test_stream_uppercase_truncation_reason_still_warns(monkeypatch):
    # Case-normalized blacklist: a gateway shouting MAX_TOKENS is still truncation.
    def handler(request: httpx.Request) -> httpx.Response:
        events = [json.dumps(_chunk({"content": "cut"}, finish="MAX_TOKENS")), "[DONE]"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert "[WARN] Kimi (kimi-k3) truncated: finish_reason=MAX_TOKENS" in out


def test_stream_disconnect_after_finish_stop_is_clean(monkeypatch):
    # Kimi pass-2 M1: the model declared completion (finish_reason=stop); a hiccup in
    # the finish->[DONE] gap must not stamp a false "interrupted" WARN on a full answer.
    class HiccupStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes(json.dumps(_chunk({"content": "full answer"}, finish="stop")))
            raise httpx.RemoteProtocolError("dropped in the finish->DONE gap")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=HiccupStream()
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "full answer"


def test_stream_disconnect_after_finish_length_warns_truncated_not_interrupted(monkeypatch):
    # Completion state beats transport state: finish=length then disconnect is a
    # TRUNCATED answer, not an interrupted stream.
    class HiccupStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _sse_bytes(json.dumps(_chunk({"content": "cut ans"}, finish="length")))
            raise httpx.RemoteProtocolError("dropped after finish")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=HiccupStream()
        )

    _install_transport(monkeypatch, handler)
    out = _call()
    assert out.startswith("cut ans")
    assert "truncated: finish_reason=length" in out
    assert "stream interrupted" not in out


def test_stream_sends_accept_event_stream_header(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept"] = request.headers.get("accept")
        events = [json.dumps(_chunk({"content": "ok"}, finish="stop")), "[DONE]"]
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=_sse_bytes(*events)
        )

    _install_transport(monkeypatch, handler)
    assert _call() == "ok"
    assert seen["accept"] == "text/event-stream"


# ---------------------------------------------------------------------------
# Codex CLI leg (OpenAI via subscription) — pure helpers
# ---------------------------------------------------------------------------


def test_codex_effort_passes_through_supported_tiers():
    assert server._codex_effort("max") == "max"
    assert server._codex_effort("xhigh") == "xhigh"
    assert server._codex_effort("high") == "high"
    assert server._codex_effort("medium") == "medium"


def test_codex_effort_clamps_low_off_and_unknown_to_medium():
    # sol-tier models reject low efforts — mirror the old _openai_effort pro-clamp.
    for effort in ("low", "minimal", "off", "", None, "weird"):
        assert server._codex_effort(effort) == "medium"


def test_codex_prompt_without_system_is_prompt_unchanged():
    assert server._codex_prompt("", "just the question") == "just the question"


def test_codex_prompt_prepends_system_preamble():
    out = server._codex_prompt("be terse", "the question")
    assert out == "<system>\nbe terse\n</system>\n\nthe question"


def test_codex_argv_shape():
    argv = server._codex_argv("/opt/homebrew/bin/codex", "gpt-5.6-sol", "max", "/tmp/s", "/tmp/o")
    assert argv == [
        "/opt/homebrew/bin/codex",
        "exec",
        "-m",
        "gpt-5.6-sol",
        "-s",
        "read-only",
        "--ephemeral",
        "--skip-git-repo-check",
        "-C",
        "/tmp/s",
        "-c",
        "model_reasoning_effort=max",
        "--color",
        "never",
        "-o",
        "/tmp/o",
        "-",
    ]


def test_stderr_tail_bounds_and_decodes():
    assert server._stderr_tail(b"boom") == "boom"
    assert server._stderr_tail(b"x" * 1000) == "x" * 300
    assert server._stderr_tail(b"") == "(no stderr)"
    assert server._stderr_tail(b"\xff\xfeok").endswith("ok")  # undecodable bytes replaced


# ---------------------------------------------------------------------------
# _openai_respond — codex exec subprocess wrapper (mocked, no real codex)
# ---------------------------------------------------------------------------


class _FakeCodexProc:
    def __init__(self, exit_code: int, stderr: bytes, delay: float = 0.0):
        self.returncode: int | None = None  # None while "running", like the real API
        self._exit_code = exit_code
        self._stderr = stderr
        self._delay = delay
        self.stdin_payload: bytes | None = None
        self.killed = False  # .kill() fallback fired
        self.killed_by_group = False  # os.killpg path fired (via the fake in _install_codex)
        self.waited = False  # reaped — the no-zombie pin
        self.pid = 4242424

    async def communicate(self, input: bytes | None = None):
        self.stdin_payload = input
        if self._delay:
            await asyncio.sleep(self._delay)
        self.returncode = self._exit_code
        return b"", self._stderr

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.waited = True
        return self.returncode


def _install_codex(
    monkeypatch, *, returncode=0, stderr=b"", answer="pong", delay=0.0, killpg_ok=False
):
    """Fake `codex` on PATH + create_subprocess_exec; writes `answer` to the -o file.

    os.killpg is ALWAYS faked (recorded in calls["killpg"]) — never a live syscall
    with the fake pid. Default raises ProcessLookupError to exercise the .kill()
    fallback; killpg_ok=True simulates a successful group kill.
    """
    proc = _FakeCodexProc(returncode, stderr, delay)
    calls: dict = {"killpg": []}

    async def fake_exec(*argv, **kwargs):
        calls["argv"] = list(argv)
        calls["kwargs"] = kwargs
        if answer is not None:
            pathlib.Path(argv[argv.index("-o") + 1]).write_text(answer)
        return proc

    def fake_killpg(pgid, sig):
        calls["killpg"].append((pgid, sig))
        if not killpg_ok:
            raise ProcessLookupError
        proc.killed_by_group = True
        proc.returncode = -9

    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    monkeypatch.setattr(server.asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(server.os, "killpg", fake_killpg)
    return proc, calls


def _openai_call(**overrides) -> str:
    kwargs = dict(system="sys", prompt="ping")
    kwargs.update(overrides)
    return asyncio.run(server._openai_respond(**kwargs))


def test_codex_respond_success_reads_last_message_file(monkeypatch):
    _proc, calls = _install_codex(monkeypatch, answer="pong from sol\n")
    assert _openai_call() == "pong from sol"
    argv = calls["argv"]
    assert argv[0] == "/fake/bin/codex"
    assert argv[argv.index("-m") + 1] == "gpt-5.6-sol"
    assert "--ephemeral" in argv and "read-only" in argv and argv[-1] == "-"
    assert "model_reasoning_effort=max" in argv  # default effort


def test_codex_respond_pipes_system_and_prompt_via_stdin(monkeypatch):
    proc, _calls = _install_codex(monkeypatch)
    _openai_call(system="be terse", prompt="the q")
    assert proc.stdin_payload == b"<system>\nbe terse\n</system>\n\nthe q"


def test_codex_respond_runs_in_isolated_scratch_cwd(monkeypatch):
    _proc, calls = _install_codex(monkeypatch)
    _openai_call()
    argv, kwargs = calls["argv"], calls["kwargs"]
    scratch = argv[argv.index("-C") + 1]
    assert kwargs["cwd"] == scratch
    assert kwargs["start_new_session"] is True
    assert "panel-codex-" in scratch  # per-call temp dir, not the repo
    # stdio pins: stdout=PIPE would reintroduce JSONL parsing / deadlock risk silently.
    assert kwargs["stdin"] is server.asyncio.subprocess.PIPE
    assert kwargs["stdout"] is server.asyncio.subprocess.DEVNULL
    assert kwargs["stderr"] is server.asyncio.subprocess.PIPE


def test_codex_respond_missing_binary_is_loud_error(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert _openai_call() == "[ERROR] codex CLI not found on PATH"


def test_codex_respond_nonzero_exit_reports_stderr_tail(monkeypatch):
    _install_codex(monkeypatch, returncode=1, stderr=b"error: not logged in\n", answer=None)
    out = _openai_call()
    assert out == "[ERROR] OpenAI (gpt-5.6-sol) codex exit 1: error: not logged in"


def test_codex_respond_empty_output_on_success_is_error(monkeypatch):
    _install_codex(monkeypatch, answer=None)  # exit 0 but no last-message file
    assert _openai_call() == "[ERROR] OpenAI (gpt-5.6-sol) empty response (exit 0)"


def test_codex_respond_timeout_kills_and_reaps(monkeypatch):
    proc, calls = _install_codex(monkeypatch, delay=5.0)  # killpg raises -> .kill() fallback
    monkeypatch.setattr(server, "STREAM_TOTAL_TIMEOUT", 0.05)
    out = _openai_call()
    assert "timed out" in out and out.startswith("[ERROR] OpenAI (gpt-5.6-sol)")
    assert calls["killpg"] == [(proc.pid, server.signal.SIGKILL)]
    assert proc.killed and proc.waited  # fallback fired, zombie reaped


def test_codex_respond_timeout_group_kill_success_skips_fallback(monkeypatch):
    proc, calls = _install_codex(monkeypatch, delay=5.0, killpg_ok=True)
    monkeypatch.setattr(server, "STREAM_TOTAL_TIMEOUT", 0.05)
    out = _openai_call()
    assert "timed out" in out
    assert calls["killpg"] == [(proc.pid, server.signal.SIGKILL)]
    assert proc.killed_by_group and not proc.killed and proc.waited


def test_codex_respond_unexpected_error_reaps_process(monkeypatch):
    # A non-timeout failure mid-communicate must not orphan a live codex (panel
    # review 2026-08-04: the original except-path returned without killing).
    proc, _calls = _install_codex(monkeypatch)

    async def boom(input=None):
        raise RuntimeError("event loop hiccup")

    proc.communicate = boom
    out = _openai_call()
    assert out == (
        "[ERROR] OpenAI (gpt-5.6-sol) codex request failed: RuntimeError: event loop hiccup"
    )
    assert proc.killed and proc.waited  # reaped on the unexpected-exception path too


def test_codex_respond_effort_flows_into_argv(monkeypatch):
    _proc, calls = _install_codex(monkeypatch)
    _openai_call(effort="low")
    assert "model_reasoning_effort=medium" in calls["argv"]  # clamped


def test_codex_env_scrubs_billable_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-would-bill")
    monkeypatch.setenv("PANEL_TEST_HARMLESS", "keep")
    env = server._codex_env()
    assert "OPENAI_API_KEY" not in env
    assert env["PANEL_TEST_HARMLESS"] == "keep"  # inheritance otherwise intact


def test_codex_respond_child_env_never_carries_the_key(monkeypatch):
    # THE runtime no-spend pin: even with the key exported in the parent env, the
    # codex child must not receive it (codex may prefer an env key over its login).
    monkeypatch.setenv("OPENAI_API_KEY", "sk-live-would-bill")
    _proc, calls = _install_codex(monkeypatch)
    _openai_call()
    child_env = calls["kwargs"]["env"]
    assert child_env is not None and "OPENAI_API_KEY" not in child_env


# ---------------------------------------------------------------------------
# Key-blind registry: openai availability = codex on PATH, never a key
# ---------------------------------------------------------------------------


def _clear_provider_keys(monkeypatch):
    for env, *_rest in server._PROVIDERS.values():
        if env:
            monkeypatch.delenv(env, raising=False)


def test_available_models_openai_present_iff_codex_on_path(monkeypatch):
    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    assert server._available_models() == ["openai"]
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert server._available_models() == []


def test_openai_registry_row_is_keyless_subscription():
    env, _fn, default, cost = server._PROVIDERS["openai"]
    assert env is None
    assert default == "gpt-5.6-sol"
    assert cost == "subscription"


def test_status_payload_openai_has_no_key_fingerprint(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: "/fake/bin/codex")
    entry = server._status_payload()["providers"]["openai"]
    assert entry == {
        "cost": "subscription",
        "default_model": "gpt-5.6-sol",
        "auth": "codex CLI (ChatGPT login)",
        "binary": "/fake/bin/codex",
    }


def test_status_payload_openai_missing_binary(monkeypatch):
    monkeypatch.setattr(server.shutil, "which", lambda _name: None)
    assert server._status_payload()["providers"]["openai"]["binary"] == "MISSING"


def test_status_payload_paid_legs_keep_key_fingerprints(monkeypatch):
    monkeypatch.setenv("MOONSHOT_API_KEY", "k")
    entry = server._status_payload()["providers"]["kimi"]
    assert entry["cost"] == "paid" and "key" in entry and "auth" not in entry


def test_server_source_cannot_read_the_openai_api_key():
    # The no-spend guarantee, scoped to READ/SEND paths: the key may be NAMED (the
    # child-env denylist needs the literal), but nothing may read its value or talk
    # to the paid API host. (Re-scoped 2026-08-04: the original "never name the key"
    # grep would have rejected the env-scrub fix itself.)
    src = pathlib.Path(server.__file__).read_text()
    assert 'environ.get("OPENAI_API_KEY"' not in src
    assert 'environ["OPENAI_API_KEY"]' not in src
    assert "api.openai.com" not in src
    assert "OPENAI_API_BASE" not in src
    assert "OPENAI_API_KEY" not in server._KEY_NAMES
    assert "OPENAI_API_KEY" in server._CODEX_ENV_DENYLIST


# ---------------------------------------------------------------------------
# Live system state in the panel prompt (state_brief + the per-leg contract)
# ---------------------------------------------------------------------------
#
# Measured 2026-09-08/09: 5 of 7 legs confirmed a wrong prior handed to them as
# "verified"; 6 of 7 endorsed a wrong reading of a PR body. The fix is to show
# every leg the same measured state and bind each claim to a line of it.

_SHA = "c" * 64
_STATE_BRIEF = (
    "LIVE STATE host=gmk measured=2026-09-10T09:00:00+00:00 sections=5 cap_bytes=8192\n"
    "## flags observed=2026-09-10T09:00:00+00:00 OK env_file=/etc/sibyl/env readable=true\n"
    "SIBYL_RISK_OVERRIDE file=set units=3/39[sibyl-a,sibyl-b,sibyl-c]\n"
    "## ledger observed=2026-09-10T09:00:00+00:00 OK db=localhost:5432/sibyl\n"
    "nfl rows=0 settled=0 open=0 oldest_open=- newest_pred=- newest_settled=-\n"
    f"sha256={_SHA}\n"
)
_EXPECTED_HEADING = (
    f"LIVE SYSTEM STATE (measured 2026-09-10T09:00:00+00:00, sha {_SHA}) — cite a line "
    "from this block, or tag the claim [UNVERIFIED]:"
)


def _capture_legs(monkeypatch):
    """Route the panel to a single fake leg and capture the system context it got."""
    seen: dict[str, str] = {}

    async def fake_gather(system, prompt, selected, models, effort):
        seen["system"] = system
        seen["prompt"] = prompt
        return {"Gemini": "leg answer"}

    monkeypatch.setattr(server, "_gather_panel", fake_gather)
    monkeypatch.setattr(server, "_select_providers", lambda providers: ["gemini"])
    return seen


def test_panel_review_with_state_brief_prepends_block_and_adds_contract(monkeypatch):
    seen = _capture_legs(monkeypatch)
    out = asyncio.run(server.panel_review(code="x = 1", focus="units", state_brief=_STATE_BRIEF))
    system = seen["system"]
    assert system.startswith(_EXPECTED_HEADING + "\n"), system[:200]
    assert "SIBYL_RISK_OVERRIDE file=set units=3/39[sibyl-a,sibyl-b,sibyl-c]" in system
    assert "nfl rows=0 settled=0" in system
    assert system.rstrip().endswith(server.PANEL_LEG_CONTRACT)
    assert "Focus especially on: units" in system
    # The block comes BEFORE the reviewer persona: it is context, not a footnote.
    assert system.index("LIVE SYSTEM STATE") < system.index("You are a senior code reviewer")
    assert f"**State:** sha {_SHA[:12]} measured 2026-09-10T09:00:00+00:00" in out


def test_panel_review_without_state_brief_has_no_block_and_no_contract(monkeypatch):
    seen = _capture_legs(monkeypatch)
    out = asyncio.run(server.panel_review(code="x = 1", focus="units"))
    system = seen["system"]
    assert "LIVE SYSTEM STATE" not in system
    assert server.PANEL_LEG_CONTRACT not in system
    assert "[UNVERIFIED]" not in system
    assert system.startswith("You are a senior code reviewer")
    assert "**State:**" not in out


def test_panel_consult_with_state_brief_prepends_block_and_adds_contract(monkeypatch):
    seen = _capture_legs(monkeypatch)
    out = asyncio.run(
        server.panel_consult(question="is nfl settling?", context="ctx", state_brief=_STATE_BRIEF)
    )
    system = seen["system"]
    assert system.startswith(_EXPECTED_HEADING + "\n")
    assert "Context: ctx" in system
    assert system.rstrip().endswith(server.PANEL_LEG_CONTRACT)
    assert seen["prompt"] == "is nfl settling?"
    assert f"**State:** sha {_SHA[:12]}" in out


def test_panel_consult_without_state_brief_is_unchanged(monkeypatch):
    seen = _capture_legs(monkeypatch)
    asyncio.run(server.panel_consult(question="q", context="ctx"))
    assert seen["system"] == (
        "Answer the question directly and specifically. Be concise but thorough.\n\nContext: ctx"
    )


def test_blank_state_brief_is_identity():
    assert server._with_live_state("sys", "") == "sys"
    assert server._with_live_state("sys", "   \n") == "sys"
    assert server._state_note("") == ""


def test_state_stamp_reads_first_and_last_line_or_unknown():
    assert server._state_stamp(_STATE_BRIEF) == ("2026-09-10T09:00:00+00:00", _SHA)
    assert server._state_stamp("no stamp here") == ("unknown", "unknown")
    heading = server._state_block("no stamp here").splitlines()[0]
    assert heading.startswith("LIVE SYSTEM STATE (measured unknown, sha unknown)")


def test_contract_text_is_the_registered_wording():
    assert server.PANEL_LEG_CONTRACT == (
        "For every load-bearing factual claim about the running system, quote the "
        "LIVE SYSTEM STATE line it rests on or tag it [UNVERIFIED]. A majority that "
        "re-derives the prompt's own arithmetic is not independent evidence."
    )

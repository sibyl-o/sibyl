"""Tests for the Ollama local LLM backend.

Verifies drop-in compatibility with the anthropic.Anthropic shape and
error surfacing (timeout, connection refused, model not found).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

from sibyl.llm.local_client import (
    LLMBackendError,
    OllamaClient,
    OllamaError,
    OllamaReadTimeoutError,
    PreflightFailure,
)


def _fake_response(
    status_code: int = 200, json_body: dict | None = None, text_body: str = ""
) -> MagicMock:
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    if json_body is not None:
        resp.json.return_value = json_body
    else:
        resp.json.side_effect = ValueError("no json")
    resp.text = text_body
    return resp


class _FakeClient:
    """Minimal context-manager-shaped stand-in for httpx.Client."""

    def __init__(self, *, response: MagicMock | None = None, exc: Exception | None = None) -> None:
        self._response = response
        self._exc = exc
        self.last_url: str | None = None
        self.last_json: dict | None = None

    def __enter__(self) -> _FakeClient:
        return self

    def __exit__(self, *exc_info) -> None:
        return None

    def post(self, url: str, json: dict | None = None) -> MagicMock:
        self.last_url = url
        self.last_json = json
        if self._exc is not None:
            raise self._exc
        assert self._response is not None
        return self._response


class TestOllamaClientHappyPath:
    def test_parses_response_shape(self):
        fake_resp = _fake_response(
            200,
            {
                "model": "llama3.1:8b",
                "message": {"role": "assistant", "content": "Hello from llama"},
                "done": True,
                "prompt_eval_count": 25,
                "eval_count": 11,
            },
        )
        fake = _FakeClient(response=fake_resp)

        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            client = OllamaClient(base_url="http://localhost:11434")
            resp = client.messages.create(
                model="llama3.1:8b",
                max_tokens=128,
                messages=[{"role": "user", "content": "Say hi"}],
                temperature=0.2,
            )

        # Response shape matches SDK surface.
        assert resp.content[0].text == "Hello from llama"
        assert resp.content[0].type == "text"
        assert resp.usage.input_tokens == 25
        assert resp.usage.output_tokens == 11
        assert resp.model == "llama3.1:8b"

        # URL and payload wired correctly.
        assert fake.last_url == "http://localhost:11434/api/chat"
        assert fake.last_json is not None
        assert fake.last_json["model"] == "llama3.1:8b"
        assert fake.last_json["stream"] is False
        assert fake.last_json["options"]["temperature"] == 0.2
        assert fake.last_json["options"]["num_predict"] == 128
        # Ollama's 4k default context silently truncates long prompts (2026-10-10).
        assert fake.last_json["options"]["num_ctx"] == 12_288

    def test_system_prepended_as_first_message(self):
        fake_resp = _fake_response(
            200,
            {"model": "x", "message": {"content": "ok"}, "prompt_eval_count": 1, "eval_count": 1},
        )
        fake = _FakeClient(response=fake_resp)

        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            OllamaClient().messages.create(
                model="x",
                max_tokens=10,
                system="You are terse.",
                messages=[{"role": "user", "content": "hi"}],
            )

        msgs = fake.last_json["messages"]
        assert msgs[0] == {"role": "system", "content": "You are terse."}
        assert msgs[1] == {"role": "user", "content": "hi"}

    def test_multimodal_content_blocks_flattened(self):
        fake_resp = _fake_response(
            200,
            {"model": "x", "message": {"content": "ok"}, "prompt_eval_count": 1, "eval_count": 1},
        )
        fake = _FakeClient(response=fake_resp)

        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            OllamaClient().messages.create(
                model="x",
                max_tokens=10,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "part one"},
                            {"type": "text", "text": "part two"},
                        ],
                    }
                ],
            )

        assert fake.last_json["messages"][0]["content"] == "part one\npart two"


class TestLLMBackendErrorHierarchy:
    def test_ollama_error_is_llm_backend_error(self):
        # run_batch catches LLMBackendError to suppress traceback noise for
        # expected backend failures (OPS_TICKET #2829).
        exc = OllamaError("Ollama connection refused at http://localhost:11434")
        assert isinstance(exc, LLMBackendError)
        assert isinstance(exc, RuntimeError)

    def test_llm_backend_error_is_runtime_error(self):
        exc = LLMBackendError("backend down")
        assert isinstance(exc, RuntimeError)

    def test_ollama_read_timeout_error_is_ollama_error(self):
        # OllamaReadTimeoutError must be a subclass of OllamaError so that
        # a bare ``except OllamaError`` catch still works for callers that
        # don't distinguish timeout vs connection errors (OPS_TICKET #2908).
        exc = OllamaReadTimeoutError("Ollama read timeout after 300.0s: timed out")
        assert isinstance(exc, OllamaError)
        assert isinstance(exc, LLMBackendError)
        assert isinstance(exc, RuntimeError)


class TestOllamaErrorPaths:
    def test_read_timeout_surfaces_as_ollama_read_timeout_error(self):
        # httpx.ReadTimeout must raise OllamaReadTimeoutError (a subclass of
        # OllamaError) so that run_batch can distinguish "server alive but slow"
        # from "connection refused" and retry appropriately (OPS_TICKET #2908).
        fake = _FakeClient(exc=httpx.ReadTimeout("read timeout"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            client = OllamaClient()
            with pytest.raises(OllamaReadTimeoutError, match="timeout"):
                client.messages.create(
                    model="x",
                    max_tokens=10,
                    messages=[{"role": "user", "content": "hi"}],
                )

    def test_connect_error_surfaces_as_ollama_error(self):
        fake = _FakeClient(exc=httpx.ConnectError("connection refused"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            client = OllamaClient()
            with pytest.raises(OllamaError, match="connection"):
                client.messages.create(
                    model="x",
                    max_tokens=10,
                    messages=[{"role": "user", "content": "hi"}],
                )

    def test_model_not_found_404_surfaces_error_body(self):
        fake_resp = _fake_response(
            404,
            {"error": "model 'mystery:13b' not found, try pulling it first"},
            text_body='{"error":"model not found"}',
        )
        fake = _FakeClient(response=fake_resp)

        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            client = OllamaClient()
            with pytest.raises(OllamaError) as excinfo:
                client.messages.create(
                    model="mystery:13b",
                    max_tokens=10,
                    messages=[{"role": "user", "content": "hi"}],
                )
        msg = str(excinfo.value)
        assert "404" in msg
        assert "not found" in msg

    def test_connect_timeout_surfaces_as_ollama_error(self):
        fake = _FakeClient(exc=httpx.ConnectTimeout("connect timeout"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            client = OllamaClient()
            with pytest.raises(OllamaError, match="timeout"):
                client.messages.create(
                    model="x",
                    max_tokens=10,
                    messages=[{"role": "user", "content": "hi"}],
                )


class TestTokenAccounting:
    def test_eval_counts_map_to_output_tokens(self):
        fake_resp = _fake_response(
            200,
            {
                "model": "llama3.1:8b",
                "message": {"content": "short answer"},
                "prompt_eval_count": 1024,
                "eval_count": 42,
            },
        )
        fake = _FakeClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            resp = OllamaClient().messages.create(
                model="llama3.1:8b",
                max_tokens=100,
                messages=[{"role": "user", "content": "hi"}],
            )
        assert resp.usage.input_tokens == 1024
        assert resp.usage.output_tokens == 42

    def test_missing_counts_default_to_zero(self):
        fake_resp = _fake_response(
            200,
            {"model": "x", "message": {"content": "ok"}},
        )
        fake = _FakeClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            resp = OllamaClient().messages.create(
                model="x",
                max_tokens=10,
                messages=[{"role": "user", "content": "hi"}],
            )
        assert resp.usage.input_tokens == 0
        assert resp.usage.output_tokens == 0


class TestResolveModel:
    """Translation layer mapping Claude names + intent strings to Ollama tags."""

    def test_passthrough_ollama_style_names(self):
        from sibyl.llm.local_client import resolve_model

        assert resolve_model("llama3.1:8b") == "llama3.1:8b"
        assert resolve_model("qwen2.5-coder:32b") == "qwen2.5-coder:32b"
        assert resolve_model("nomic-embed-text:latest") == "nomic-embed-text:latest"

    def test_claude_haiku_maps_to_fast_tier(self):
        from sibyl.llm.local_client import resolve_model

        assert resolve_model("claude-haiku-4-5-20251001") == "llama3.1:8b"
        assert resolve_model("claude-3-haiku-20240307") == "llama3.1:8b"
        assert resolve_model("claude-3-5-haiku-20241022") == "llama3.1:8b"

    def test_claude_sonnet_and_opus_map_to_quality_tier(self):
        from sibyl.llm.local_client import resolve_model

        assert resolve_model("claude-sonnet-4-5-20250929") == "llama3.3:70b-instruct-q4_K_M"
        assert resolve_model("claude-3-5-sonnet-20241022") == "llama3.3:70b-instruct-q4_K_M"
        assert resolve_model("claude-opus-4") == "llama3.3:70b-instruct-q4_K_M"
        assert resolve_model("claude-3-opus-20240229") == "llama3.3:70b-instruct-q4_K_M"

    def test_intent_strings_route_to_current_best(self):
        from sibyl.llm.local_client import resolve_model

        assert resolve_model("fast") == "llama3.1:8b"
        assert resolve_model("quality").startswith("llama3.3:70b")
        assert resolve_model("code").startswith("qwen2.5-coder")
        assert resolve_model("vision").startswith("llama3.2-vision")
        assert resolve_model("embedding").startswith("nomic-embed-text")

    def test_unknown_model_passes_through_unchanged(self):
        from sibyl.llm.local_client import resolve_model

        # Lets Ollama itself error on bad tags rather than faking a translation.
        assert resolve_model("totally-unknown-model") == "totally-unknown-model"

    def test_invoke_applies_translation(self):
        """_invoke resolves the model before constructing the payload."""
        fake_resp = _fake_response(
            200,
            {"model": "llama3.1:8b", "message": {"content": "ok"}},
        )
        fake = _FakeClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            OllamaClient().messages.create(
                model="claude-haiku-4-5-20251001",  # caller-supplied Claude name
                max_tokens=10,
                messages=[{"role": "user", "content": "hi"}],
            )
        # Verify the POST payload was rewritten with the translated tag.
        assert fake.last_json is not None
        assert fake.last_json["model"] == "llama3.1:8b"


class _FakeGetClient:
    """Context-manager-shaped fake for httpx.Client supporting GET requests."""

    def __init__(self, *, response: MagicMock | None = None, exc: Exception | None = None) -> None:
        self._response = response
        self._exc = exc
        self.last_url: str | None = None

    def __enter__(self) -> _FakeGetClient:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        return None

    def get(self, url: str, **_kwargs: Any) -> MagicMock:
        self.last_url = url
        if self._exc is not None:
            raise self._exc
        assert self._response is not None
        return self._response


class TestCheckAvailable:
    """OllamaClient.check_available — pre-flight reachability and model check.

    Contract (#1851 panel round): the pre-flight may report a failure ONLY on
    unambiguous down (connection refused/unreachable → ``backend_down``) or a
    confirmed absent model (``model_missing``). Everything else — read/connect
    timeouts (slow-but-alive Ollama IS the production scenario), HTTP 5xx from
    /api/tags, unparseable or odd-shaped JSON — is INCONCLUSIVE: warn and
    return ``None`` so the batch proceeds and the circuit breaker / time
    budget own slowness. And it must structurally never raise.
    """

    def test_server_reachable_no_model_check_returns_none(self):
        fake_resp = _fake_response(200, {"models": [{"name": "llama3.1:8b"}]})
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            assert OllamaClient().check_available() is None

    def test_pings_api_tags_endpoint(self):
        fake_resp = _fake_response(200, {"models": []})
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            OllamaClient(base_url="http://localhost:11434").check_available()
        assert fake.last_url == "http://localhost:11434/api/tags"

    def test_model_present_returns_none(self):
        fake_resp = _fake_response(
            200,
            {"models": [{"name": "llama3.1:8b"}, {"name": "qwen2.5-coder:32b"}]},
        )
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            # claude-haiku-4-5-20251001 resolves to llama3.1:8b via prefix match.
            result = OllamaClient().check_available(model="claude-haiku-4-5-20251001")
        assert result is None

    # -- conclusive failures → structured PreflightFailure ------------------

    def test_server_down_connect_error_returns_backend_down(self):
        fake = _FakeGetClient(exc=httpx.ConnectError("connection refused"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available()
        assert isinstance(result, PreflightFailure)
        assert result.reason == "backend_down"
        assert "not reachable" in result.message

    def test_model_missing_names_resolved_tag_and_pull_command(self):
        # The message must name the Ollama tag (not the Claude model name)
        # and include the pull command so the incident digest surfaces it.
        fake_resp = _fake_response(200, {"models": [{"name": "qwen2.5-coder:32b"}]})
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available(model="claude-haiku-4-5-20251001")
        assert isinstance(result, PreflightFailure)
        assert result.reason == "model_missing"
        assert "llama3.1:8b" in result.message
        assert "ollama pull llama3.1:8b" in result.message

    def test_model_missing_with_direct_ollama_tag(self):
        fake_resp = _fake_response(200, {"models": [{"name": "llama3.1:8b"}]})
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available(model="llama3.3:70b-instruct-q4_K_M")
        assert isinstance(result, PreflightFailure)
        assert result.reason == "model_missing"
        assert "llama3.3:70b-instruct-q4_K_M" in result.message

    # -- inconclusive → None (warn, proceed) --------------------------------

    def test_read_timeout_is_inconclusive_returns_none(self):
        # ReadTimeout subclasses httpx.HTTPError and was being classified as
        # backend_down. A slow-but-alive Ollama is THE production scenario —
        # the breaker/time-budget own slowness, not the pre-flight.
        fake = _FakeGetClient(exc=httpx.ReadTimeout("read timed out"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available(model="claude-haiku-4-5-20251001")
        assert result is None

    def test_connect_timeout_is_inconclusive_returns_none(self):
        # Starved accept queues on a loaded box — alive, not down.
        fake = _FakeGetClient(exc=httpx.ConnectTimeout("timeout"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available()
        assert result is None

    @pytest.mark.parametrize(
        "exc",
        [
            httpx.ReadTimeout("read timed out"),
            httpx.ConnectTimeout("timeout"),
            httpx.PoolTimeout("pool exhausted"),
        ],
    )
    def test_raise_on_timeout_raises_probe_timeout(self, exc):
        # #2578 panel row 1: the post-flight probe runs after the batch, where a
        # timeout means a hung server, so it opts in to seeing the timeout. The
        # default (the pre-flight above) is unchanged.
        from sibyl.llm.local_client import ProbeTimeout

        fake = _FakeGetClient(exc=exc)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            with pytest.raises(ProbeTimeout) as info:
                OllamaClient().check_available(model="llama3.1:8b", raise_on_timeout=True)
        assert isinstance(info.value, LLMBackendError)
        assert info.value.__cause__ is exc

    def test_raise_on_timeout_still_classifies_the_rest(self):
        # Must-survive: opting in changes only the timeout branch.
        fake = _FakeGetClient(exc=httpx.ConnectError("connection refused"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available(raise_on_timeout=True)
        assert isinstance(result, PreflightFailure)
        assert result.reason == "backend_down"
        fake = _FakeGetClient(response=_fake_response(500, text_body="boom"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            assert OllamaClient().check_available(raise_on_timeout=True) is None

    @pytest.mark.parametrize(
        ("kwargs", "kind"),
        [
            ({"exc": httpx.ReadError("reset by peer")}, "transport_error"),
            ({"exc": httpx.RemoteProtocolError("bad framing")}, "transport_error"),
            ({"exc": httpx.WriteError("broken pipe")}, "transport_error"),
            ({"response": _fake_response(500, text_body="boom")}, "http_500"),
            ({"response": _fake_response(503, text_body="busy")}, "http_503"),
            ({"response": _fake_response(200, text_body="not json")}, "unparseable"),
            ({"response": _fake_response(200, json_body={"models": "x"})}, "unparseable"),
        ],
    )
    def test_raise_on_inconclusive_names_what_was_swallowed(self, kwargs, kind):
        # #2592 fold-1 verify F2: a post-flight caller must be able to tell
        # "answered, model listed" from "swallowed an error"; both returned
        # None. Opt-in only: without it the same input is still None.
        from sibyl.llm.local_client import ProbeInconclusive

        fake = _FakeGetClient(**kwargs)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            with pytest.raises(ProbeInconclusive) as info:
                OllamaClient().check_available(model="llama3.1:8b", raise_on_inconclusive=True)
        assert info.value.kind == kind
        assert isinstance(info.value, LLMBackendError)
        fake = _FakeGetClient(**kwargs)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            assert OllamaClient().check_available(model="llama3.1:8b") is None

    def test_raise_on_inconclusive_leaves_the_conclusive_answers_alone(self):
        # Must-survive controls: ok, backend_down, model_missing and a timeout
        # (ProbeTimeout or None, per raise_on_timeout) are unchanged.
        from sibyl.llm.local_client import ProbeInconclusive, ProbeTimeout

        listed = {"models": [{"name": "llama3.1:8b"}]}
        ok = _FakeGetClient(response=_fake_response(200, listed))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=ok):
            assert (
                OllamaClient().check_available(model="llama3.1:8b", raise_on_inconclusive=True)
                is None
            )
            assert OllamaClient().check_available(raise_on_inconclusive=True) is None
        down = _FakeGetClient(exc=httpx.ConnectError("refused"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=down):
            result = OllamaClient().check_available(raise_on_inconclusive=True)
        assert isinstance(result, PreflightFailure)
        assert result.reason == "backend_down"
        other = _FakeGetClient(response=_fake_response(200, {"models": [{"name": "other:1b"}]}))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=other):
            result = OllamaClient().check_available(model="llama3.1:8b", raise_on_inconclusive=True)
        assert isinstance(result, PreflightFailure)
        assert result.reason == "model_missing"
        hang = _FakeGetClient(exc=httpx.ReadTimeout("slow"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=hang):
            assert OllamaClient().check_available(raise_on_inconclusive=True) is None
            with pytest.raises(ProbeTimeout) as info:
                OllamaClient().check_available(raise_on_timeout=True, raise_on_inconclusive=True)
        assert not isinstance(info.value, ProbeInconclusive)

    def test_pool_timeout_is_inconclusive_returns_none(self):
        fake = _FakeGetClient(exc=httpx.PoolTimeout("pool exhausted"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available()
        assert result is None

    def test_http_5xx_is_inconclusive_returns_none(self):
        # /api/tags answering 500 means the server is ALIVE (it spoke HTTP).
        fake_resp = _fake_response(500, text_body="internal server error")
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available()
        assert result is None

    def test_unparseable_model_list_skips_check(self):
        # If /api/tags responds 200 but with non-JSON, server is at least up —
        # skip the model check rather than raising.
        fake_resp = MagicMock(spec=httpx.Response)
        fake_resp.status_code = 200
        fake_resp.json.side_effect = ValueError("bad json")
        fake_resp.text = "not json"
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available(model="claude-haiku-4-5-20251001")
        assert result is None  # server up, model check skipped — not an error

    # -- never raises, structurally -----------------------------------------

    @pytest.mark.parametrize(
        "body",
        [None, [], "weird", {"models": None}, {"models": ["llama3.1:8b", 42]}],
        ids=["null-body", "list-body", "str-body", "null-models", "non-dict-entries"],
    )
    def test_odd_shaped_json_bodies_return_none_without_raising(self, body):
        # ``data.get`` / ``m.get`` on non-dict bodies raises AttributeError,
        # which the old (ValueError, KeyError, TypeError) net did not catch.
        fake_resp = MagicMock(spec=httpx.Response)
        fake_resp.status_code = 200
        fake_resp.json.return_value = body
        fake_resp.text = "odd"
        fake = _FakeGetClient(response=fake_resp)
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available(model="claude-haiku-4-5-20251001")
        assert result is None

    def test_resolve_model_raising_returns_none_without_raising(self):
        # resolve_model used to run OUTSIDE any try guard — a raise there
        # escaped a method documented as "never raises".
        fake_resp = _fake_response(200, {"models": [{"name": "llama3.1:8b"}]})
        fake = _FakeGetClient(response=fake_resp)
        with (
            patch("sibyl.llm.local_client.httpx.Client", return_value=fake),
            patch(
                "sibyl.llm.local_client.resolve_model",
                side_effect=RuntimeError("resolver exploded"),
            ),
        ):
            result = OllamaClient().check_available(model="claude-haiku-4-5-20251001")
        assert result is None

    def test_generic_httpx_error_is_inconclusive_returns_none(self):
        fake = _FakeGetClient(exc=httpx.HTTPError("protocol weirdness"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            result = OllamaClient().check_available()
        assert result is None


@pytest.mark.parametrize(
    ("env", "expected"), [("16384", 16384), ("0", 12_288), ("-5", 12_288), ("abc", 12_288)]
)
def test_num_ctx_env_override_falls_back_on_invalid_values(monkeypatch, env, expected) -> None:
    from sibyl.llm.local_client import OllamaClient

    monkeypatch.setenv("SIBYL_OLLAMA_NUM_CTX", env)
    assert OllamaClient(base_url="http://localhost:11434")._num_ctx == expected

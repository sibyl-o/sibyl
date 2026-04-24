"""Tests for the Ollama local LLM backend.

Verifies drop-in compatibility with the anthropic.Anthropic shape and
error surfacing (timeout, connection refused, model not found).
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx
import pytest

from sibyl.llm.local_client import OllamaClient, OllamaError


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


class TestOllamaErrorPaths:
    def test_read_timeout_surfaces_as_ollama_error(self):
        fake = _FakeClient(exc=httpx.ReadTimeout("read timeout"))
        with patch("sibyl.llm.local_client.httpx.Client", return_value=fake):
            client = OllamaClient()
            with pytest.raises(OllamaError, match="timeout"):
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

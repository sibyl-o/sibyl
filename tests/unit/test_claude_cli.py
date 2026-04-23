"""Tests for the Claude Code CLI subprocess shim.

Verifies drop-in compatibility with the anthropic.Anthropic shape so
existing callers (SupervisorAnalyst et al.) can migrate with a single
import swap.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from sibyl.claude_cli import Anthropic, ClaudeCliClient


class _FakeCompletedProcess:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestClaudeCliClient:
    def test_invokes_claude_binary_with_json_format(self, monkeypatch):
        fake = _FakeCompletedProcess(
            stdout=json.dumps({
                "type": "result",
                "result": "Hello from Claude",
                "usage": {"input_tokens": 42, "output_tokens": 7},
            })
        )
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["input"] = kwargs.get("input")
            captured["env"] = kwargs.get("env")
            return fake

        monkeypatch.setattr("subprocess.run", fake_run)

        client = ClaudeCliClient()
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=1024,
            messages=[{"role": "user", "content": "What is 2+2?"}],
        )

        # Binary name + JSON output flag both present.
        assert "claude" in captured["cmd"][0]
        assert "--print" in captured["cmd"]
        assert "--output-format" in captured["cmd"]
        assert "json" in captured["cmd"]
        # Response shape matches SDK.
        assert resp.content[0].text == "Hello from Claude"
        assert resp.usage.input_tokens == 42
        assert resp.usage.output_tokens == 7

    def test_env_is_scrubbed_of_secrets(self, monkeypatch):
        fake = _FakeCompletedProcess(stdout='{"type":"result","result":"ok","usage":{}}')
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["env"] = kwargs.get("env")
            return fake

        monkeypatch.setattr("subprocess.run", fake_run)
        monkeypatch.setenv("ALPACA_API_KEY", "secret-alpaca")
        monkeypatch.setenv("KALSHI_PRIVATE_KEY", "secret-kalshi")
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "secret-slack")

        ClaudeCliClient().messages.create(
            model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
        )

        env = captured["env"]
        # Only PATH, HOME, TERM reach the CLI subprocess.
        assert "ALPACA_API_KEY" not in env
        assert "KALSHI_PRIVATE_KEY" not in env
        assert "SLACK_WEBHOOK_URL" not in env
        assert "PATH" in env
        assert "HOME" in env

    def test_raw_text_fallback_when_output_not_json(self, monkeypatch):
        fake = _FakeCompletedProcess(stdout="Plain text reply, no JSON envelope.")

        monkeypatch.setattr("subprocess.run", lambda cmd, **kw: fake)

        resp = ClaudeCliClient().messages.create(
            model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
        )
        assert resp.content[0].text == "Plain text reply, no JSON envelope."

    def test_nonzero_exit_raises(self, monkeypatch):
        fake = _FakeCompletedProcess(
            returncode=2, stdout="", stderr="claude: not authenticated"
        )
        monkeypatch.setattr("subprocess.run", lambda cmd, **kw: fake)

        with pytest.raises(RuntimeError, match="claude CLI exited 2"):
            ClaudeCliClient().messages.create(
                model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
            )

    def test_system_and_user_messages_flattened(self, monkeypatch):
        fake = _FakeCompletedProcess(stdout='{"type":"result","result":"ok","usage":{}}')
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["input"] = kwargs.get("input")
            return fake

        monkeypatch.setattr("subprocess.run", fake_run)

        ClaudeCliClient().messages.create(
            model="x",
            max_tokens=10,
            system="You are a helpful assistant.",
            messages=[{"role": "user", "content": "Solve 2+2."}],
        )
        prompt = captured["input"]
        assert "# System instructions" in prompt
        assert "You are a helpful assistant." in prompt
        assert "# User" in prompt
        assert "Solve 2+2." in prompt


class TestAnthropicFactory:
    def test_default_returns_cli_client(self, monkeypatch):
        monkeypatch.delenv("SIBYL_CLAUDE_BACKEND", raising=False)
        client = Anthropic(api_key="ignored")
        assert isinstance(client, ClaudeCliClient)

    def test_cli_explicit_returns_cli_client(self, monkeypatch):
        monkeypatch.setenv("SIBYL_CLAUDE_BACKEND", "cli")
        client = Anthropic(api_key="ignored")
        assert isinstance(client, ClaudeCliClient)

    def test_api_backend_routes_to_sdk(self, monkeypatch):
        # If anthropic SDK isn't installed, this test is skipped.
        pytest.importorskip("anthropic")
        monkeypatch.setenv("SIBYL_CLAUDE_BACKEND", "api")
        import anthropic as real_sdk

        client = Anthropic(api_key="sk-test")
        assert isinstance(client, real_sdk.Anthropic)

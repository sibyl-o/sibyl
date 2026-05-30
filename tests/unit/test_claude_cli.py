"""Tests for the Claude Code CLI subprocess shim.

Verifies drop-in compatibility with the anthropic.Anthropic shape so
existing callers (SupervisorAnalyst et al.) can migrate with a single
import swap.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess

import pytest

from sibyl.claude_cli import Anthropic, ClaudeCliClient


class _FakePopen:
    """Stand-in for ``subprocess.Popen``.

    ``_invoke`` uses ``Popen`` + ``communicate()`` (not ``subprocess.run``) so
    a timeout can kill claude's whole process group. ``communicate`` sets
    ``returncode`` the way the real Popen does once the child exits.
    """

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self._returncode = returncode
        self._stdout = stdout
        self._stderr = stderr
        self.returncode: int | None = None
        self.pid = 4242

    def communicate(self, input=None, timeout=None):  # noqa: A002 - match stdlib kwarg name
        self.returncode = self._returncode
        return self._stdout, self._stderr


class TestClaudeCliClient:
    def test_invokes_claude_binary_with_json_format(self, monkeypatch):
        fake = _FakePopen(
            stdout=json.dumps(
                {
                    "type": "result",
                    "result": "Hello from Claude",
                    "usage": {"input_tokens": 42, "output_tokens": 7},
                }
            )
        )
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            captured["start_new_session"] = kwargs.get("start_new_session")
            orig = fake.communicate

            def comm(input=None, timeout=None):
                captured["input"] = input
                return orig(input=input, timeout=timeout)

            fake.communicate = comm
            return fake

        monkeypatch.setattr("subprocess.Popen", fake_popen)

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
        # Prompt is fed via communicate(input=...).
        assert "What is 2+2?" in captured["input"]
        # Own process group so a timeout can kill the whole tree.
        assert captured["start_new_session"] is True
        # Response shape matches SDK.
        assert resp.content[0].text == "Hello from Claude"
        assert resp.usage.input_tokens == 42
        assert resp.usage.output_tokens == 7

    def test_env_is_scrubbed_of_secrets(self, monkeypatch):
        fake = _FakePopen(stdout='{"type":"result","result":"ok","usage":{}}')
        captured = {}

        def fake_popen(cmd, **kwargs):
            captured["env"] = kwargs.get("env")
            return fake

        monkeypatch.setattr("subprocess.Popen", fake_popen)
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
        fake = _FakePopen(stdout="Plain text reply, no JSON envelope.")

        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)

        resp = ClaudeCliClient().messages.create(
            model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
        )
        assert resp.content[0].text == "Plain text reply, no JSON envelope."

    def test_nonzero_exit_raises(self, monkeypatch):
        fake = _FakePopen(returncode=2, stdout="", stderr="claude: not authenticated")
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)

        with pytest.raises(RuntimeError, match="claude CLI exited 2"):
            ClaudeCliClient().messages.create(
                model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
            )

    def test_system_and_user_messages_flattened(self, monkeypatch):
        fake = _FakePopen(stdout='{"type":"result","result":"ok","usage":{}}')
        captured = {}

        def fake_popen(cmd, **kwargs):
            orig = fake.communicate

            def comm(input=None, timeout=None):
                captured["input"] = input
                return orig(input=input, timeout=timeout)

            fake.communicate = comm
            return fake

        monkeypatch.setattr("subprocess.Popen", fake_popen)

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

    def test_timeout_kills_process_group(self, monkeypatch):
        """On timeout, _invoke SIGKILLs the whole process group (not just the
        direct child) and reaps it, then raises. Fix for the hang that wedged
        the autonomous prompt-optimize loop: claude's helper processes keep the
        stdout pipe open, so a plain kill leaves communicate() blocking forever.
        """
        calls = {"communicate": 0}
        recorded: dict[str, object] = {}

        class _HangingPopen:
            def __init__(self, *a, **k):
                self.pid = 99999
                self.returncode = None

            def communicate(self, input=None, timeout=None):
                calls["communicate"] += 1
                if calls["communicate"] == 1:
                    # First call simulates the hang hitting the timeout.
                    raise subprocess.TimeoutExpired(cmd="claude", timeout=timeout)
                return "", ""  # the post-kill reap call

        monkeypatch.setattr("subprocess.Popen", lambda *a, **k: _HangingPopen())
        monkeypatch.setattr("os.getpgid", lambda pid: pid)
        monkeypatch.setattr(
            "os.killpg",
            lambda pgid, sig: recorded.__setitem__("killed", (pgid, sig)),
        )

        with pytest.raises(RuntimeError, match="timed out"):
            ClaudeCliClient().messages.create(
                model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
            )

        # Killed the right group with SIGKILL, and reaped afterward.
        assert recorded.get("killed") == (99999, signal.SIGKILL)
        assert calls["communicate"] == 2

    def test_missing_binary_raises_clear_error(self, monkeypatch):
        monkeypatch.setenv("SIBYL_CLAUDE_CLI_BIN", "/nonexistent/claude-xyz-does-not-exist")

        def boom(*a, **k):
            raise FileNotFoundError(2, "No such file or directory")

        monkeypatch.setattr("subprocess.Popen", boom)
        with pytest.raises(RuntimeError, match="not found"):
            ClaudeCliClient().messages.create(
                model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
            )


# Reference signal/os so linters don't flag the imports as unused when the
# above asserts are edited; they ARE used in test_timeout_kills_process_group.
_ = (signal.SIGKILL, os.getpid)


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

"""Tests for the shared claude/ollama invocation layer."""

from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

from sibyl.learning import claude_print_invoker as cpi


class TestResolveClaudeBin:
    def test_respects_explicit_override(self, tmp_path, monkeypatch):
        custom = tmp_path / "my-claude"
        custom.write_text("")
        monkeypatch.setenv("SIBYL_CLAUDE_CLI_BIN", str(custom))
        assert cpi.resolve_claude_bin() == str(custom)

    def test_ignores_override_pointing_at_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SIBYL_CLAUDE_CLI_BIN", str(tmp_path / "nope"))
        # Should fall through to the next path (pinned or which/claude)
        # — we just verify the override didn't win.
        assert cpi.resolve_claude_bin() != str(tmp_path / "nope")

    def test_falls_back_to_which(self, monkeypatch):
        monkeypatch.delenv("SIBYL_CLAUDE_CLI_BIN", raising=False)
        # Force the pinned check to fail, force shutil.which to find something.
        with patch("sibyl.learning.claude_print_invoker.Path") as mock_path:
            mock_path.return_value.is_file.return_value = False  # pinned absent
            with patch("sibyl.learning.claude_print_invoker.shutil.which") as mock_which:
                mock_which.return_value = "/usr/local/bin/claude"
                assert cpi.resolve_claude_bin() == "/usr/local/bin/claude"


class TestClaudeSubprocessEnv:
    def test_strips_anthropic_api_key(self, monkeypatch):
        """CRITICAL: the auth-routing regression that lost us a session."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-leaked")
        env = cpi.claude_subprocess_env()
        assert "ANTHROPIC_API_KEY" not in env

    def test_strips_all_known_anthropic_creds(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "y")
        monkeypatch.setenv("CLAUDE_CODE_API_KEY", "z")
        env = cpi.claude_subprocess_env()
        for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"):
            assert k not in env

    def test_preserves_other_env(self, monkeypatch):
        monkeypatch.setenv("PATH", "/foo:/bar")
        monkeypatch.setenv("DB_HOST", "localhost")
        env = cpi.claude_subprocess_env()
        assert env["PATH"] == "/foo:/bar"
        assert env["DB_HOST"] == "localhost"


class TestCallClaude:
    def _make_completed(self, returncode, stdout="", stderr=""):
        return subprocess.CompletedProcess(
            args=["claude", "--print"], returncode=returncode, stdout=stdout, stderr=stderr
        )

    def test_returns_stdout_on_success(self):
        with patch("sibyl.learning.claude_print_invoker.subprocess.run") as mock_run:
            mock_run.return_value = self._make_completed(0, stdout="hello world\n")
            assert cpi.call_claude("prompt") == "hello world\n"

    def test_returns_none_on_filenotfound(self):
        with patch("sibyl.learning.claude_print_invoker.subprocess.run") as mock_run:
            mock_run.side_effect = FileNotFoundError("no claude")
            assert cpi.call_claude("prompt") is None

    def test_returns_none_on_timeout(self):
        with patch("sibyl.learning.claude_print_invoker.subprocess.run") as mock_run:
            mock_run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=10)
            assert cpi.call_claude("prompt", timeout_s=10) is None

    def test_returns_none_on_nonzero_exit(self):
        with patch("sibyl.learning.claude_print_invoker.subprocess.run") as mock_run:
            mock_run.return_value = self._make_completed(1, stderr="boom")
            assert cpi.call_claude("prompt") is None


class TestCallOllama:
    def test_returns_text_on_success(self):
        fake_resp = json.dumps({"response": "from ollama"}).encode("utf-8")

        class _Resp:
            def read(self):
                return fake_resp

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("urllib.request.urlopen", return_value=_Resp()):
            assert cpi.call_ollama("prompt") == "from ollama"

    def test_returns_none_on_url_error(self):
        import urllib.error

        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("dead")):
            assert cpi.call_ollama("prompt") is None

    def test_returns_none_on_empty_response_field(self):
        fake_resp = json.dumps({"response": ""}).encode("utf-8")

        class _Resp:
            def read(self):
                return fake_resp

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        with patch("urllib.request.urlopen", return_value=_Resp()):
            assert cpi.call_ollama("prompt") is None


class TestCallLlm:
    def test_prefers_claude(self, tmp_path, monkeypatch):
        """When claude succeeds, ollama is never called."""
        monkeypatch.chdir(tmp_path)
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value="claude-said"),
            patch(
                "sibyl.learning.claude_print_invoker.call_ollama", return_value="ollama-said"
            ) as mock_ollama,
        ):
            out, provider = cpi.call_llm("prompt")
        assert out == "claude-said"
        assert provider == "claude"
        mock_ollama.assert_not_called()

    def test_falls_back_to_ollama(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value=None),
            patch("sibyl.learning.claude_print_invoker.call_ollama", return_value="ollama-said"),
        ):
            out, provider = cpi.call_llm("prompt")
        assert out == "ollama-said"
        assert provider == "ollama"

    def test_returns_none_when_both_fail(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value=None),
            patch("sibyl.learning.claude_print_invoker.call_ollama", return_value=None),
        ):
            out, provider = cpi.call_llm("prompt")
        assert out is None
        assert provider == "none"


class TestRecordProviderUse:
    def test_creates_counter_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cpi.record_provider_use("claude", ok=True)
        counter_file = tmp_path / "data" / "llm_provider_stats.json"
        assert counter_file.exists()
        data = json.loads(counter_file.read_text())
        assert data["by_provider"]["claude"]["ok"] == 1
        assert data["last_call"]["provider"] == "claude"

    def test_accumulates_across_calls(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        cpi.record_provider_use("claude", ok=True)
        cpi.record_provider_use("claude", ok=False)
        cpi.record_provider_use("ollama", ok=True)
        counter_file = tmp_path / "data" / "llm_provider_stats.json"
        data = json.loads(counter_file.read_text())
        assert data["by_provider"]["claude"]["ok"] == 1
        assert data["by_provider"]["claude"]["fail"] == 1
        assert data["by_provider"]["ollama"]["ok"] == 1
        # last_call reflects the most recent attempt
        assert data["last_call"]["provider"] == "ollama"

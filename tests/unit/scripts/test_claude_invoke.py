"""Tests for scripts/claude_invoke.py — the shell-routine claude wrapper."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / "scripts" / "claude_invoke.py"
_spec = importlib.util.spec_from_file_location("claude_invoke", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
ci_module = sys.modules.setdefault("claude_invoke", importlib.util.module_from_spec(_spec))
_spec.loader.exec_module(ci_module)


@pytest.fixture
def tmp_stats(tmp_path, monkeypatch):
    """Redirect the provider-stats file to a tmp path per-test."""
    monkeypatch.setattr(ci_module, "_PROVIDER_STATS_PATH", tmp_path / "stats.json")
    return tmp_path / "stats.json"


def _stats_with_history(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"history": entries}, indent=2))


class TestCircuitBreaker:
    def test_no_file_means_closed(self, tmp_stats):
        open_, reason = ci_module._circuit_breaker_open()
        assert not open_
        assert "no prior provider stats" in reason

    def test_unreadable_file_assumed_closed(self, tmp_stats):
        tmp_stats.parent.mkdir(parents=True, exist_ok=True)
        tmp_stats.write_text("not-json")
        open_, reason = ci_module._circuit_breaker_open()
        assert not open_

    def test_under_threshold_failures_are_closed(self, tmp_stats):
        now = datetime.now(UTC)
        # 4 consecutive claude fails (under threshold of 5)
        entries = [
            {"provider": "claude", "ok": False, "ts": (now - timedelta(minutes=i)).isoformat()}
            for i in range(4)
        ]
        _stats_with_history(tmp_stats, entries)
        open_, reason = ci_module._circuit_breaker_open()
        assert not open_
        assert "4 consecutive" in reason

    def test_threshold_failures_open_breaker(self, tmp_stats):
        now = datetime.now(UTC)
        entries = [
            {"provider": "claude", "ok": False, "ts": (now - timedelta(minutes=i)).isoformat()}
            for i in range(5)
        ]
        _stats_with_history(tmp_stats, entries)
        open_, reason = ci_module._circuit_breaker_open()
        assert open_
        assert "threshold reached" in reason

    def test_success_breaks_the_streak(self, tmp_stats):
        """Even with many earlier fails, ONE recent success resets the count.

        History list is append-only chronological — most recent at the end.
        ``_circuit_breaker_open`` iterates in reverse so it sees the
        success first and breaks before counting prior failures.
        """
        now = datetime.now(UTC)
        entries = [
            # Earlier: 10 failures
            *[
                {
                    "provider": "claude",
                    "ok": False,
                    "ts": (now - timedelta(minutes=10 - i)).isoformat(),
                }
                for i in range(10)
            ],
            # Most recent call: success
            {"provider": "claude", "ok": True, "ts": now.isoformat()},
        ]
        _stats_with_history(tmp_stats, entries)
        open_, _ = ci_module._circuit_breaker_open()
        assert not open_

    def test_old_failures_outside_window_ignored(self, tmp_stats):
        """Failures from >24h ago do not count toward the breaker."""
        old = datetime.now(UTC) - timedelta(days=2)
        entries = [
            {"provider": "claude", "ok": False, "ts": (old - timedelta(minutes=i)).isoformat()}
            for i in range(10)
        ]
        _stats_with_history(tmp_stats, entries)
        open_, _ = ci_module._circuit_breaker_open()
        assert not open_

    def test_non_claude_entries_dont_count(self, tmp_stats):
        """Ollama failures don't pop the breaker for the claude path."""
        now = datetime.now(UTC)
        entries = [
            {"provider": "ollama", "ok": False, "ts": (now - timedelta(minutes=i)).isoformat()}
            for i in range(10)
        ]
        _stats_with_history(tmp_stats, entries)
        open_, _ = ci_module._circuit_breaker_open()
        assert not open_


class TestAppendHistory:
    def test_appends_to_history(self, tmp_stats):
        ci_module._append_history("claude", ok=True)
        ci_module._append_history("ollama", ok=False)
        stats = json.loads(tmp_stats.read_text())
        assert len(stats["history"]) == 2
        assert stats["history"][0]["provider"] == "claude"
        assert stats["history"][0]["ok"] is True
        assert stats["history"][1]["provider"] == "ollama"
        assert stats["history"][1]["ok"] is False

    def test_caps_history_at_500_entries(self, tmp_stats):
        """Long-running routines shouldn't grow this file unbounded."""
        for _ in range(600):
            ci_module._append_history("claude", ok=True)
        stats = json.loads(tmp_stats.read_text())
        assert len(stats["history"]) == 500


class TestMain:
    """End-to-end tests of the CLI behavior."""

    def _stdin(self, monkeypatch, prompt: str):
        monkeypatch.setattr("sys.stdin", io.StringIO(prompt))
        # mock isatty to return False so we don't bail on "no prompt"
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

    def test_circuit_state_emits_json_and_exits_0(self, tmp_stats, capsys):
        rc = ci_module.main(["--circuit-state"])
        assert rc == 0
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert "open" in parsed
        assert "threshold" in parsed
        assert "window_hours" in parsed

    def test_claude_success_writes_output_provider_tag(self, tmp_stats, monkeypatch, capsys):
        self._stdin(monkeypatch, "test prompt")
        with patch(
            "sibyl.learning.claude_print_invoker.call_claude",
            return_value="claude said something",
        ):
            rc = ci_module.main([])
        assert rc == 0
        captured = capsys.readouterr()
        assert captured.out == "claude said something"
        assert "provider=claude" in captured.err

    def test_claude_failure_falls_back_to_ollama(self, tmp_stats, monkeypatch, capsys):
        self._stdin(monkeypatch, "test prompt")
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value=None),
            patch("sibyl.learning.claude_print_invoker.call_ollama", return_value="ollama said"),
        ):
            rc = ci_module.main([])
        assert rc == 0
        captured = capsys.readouterr()
        assert captured.out == "ollama said"
        assert "provider=ollama" in captured.err

    def test_both_fail_returns_2(self, tmp_stats, monkeypatch, capsys):
        self._stdin(monkeypatch, "test prompt")
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value=None),
            patch("sibyl.learning.claude_print_invoker.call_ollama", return_value=None),
        ):
            rc = ci_module.main([])
        assert rc == 2
        captured = capsys.readouterr()
        assert "both_providers_failed" in captured.err

    def test_no_fallback_skips_ollama(self, tmp_stats, monkeypatch, capsys):
        """When --no-fallback is passed (code-edit paths), Ollama is not tried."""
        self._stdin(monkeypatch, "test prompt")
        with (
            patch("sibyl.learning.claude_print_invoker.call_claude", return_value=None),
            patch(
                "sibyl.learning.claude_print_invoker.call_ollama",
                return_value="ollama said",
            ) as mock_ollama,
        ):
            rc = ci_module.main(["--no-fallback"])
        assert rc == 2
        mock_ollama.assert_not_called()
        captured = capsys.readouterr()
        assert "no_fallback" in captured.err

    def test_circuit_open_skips_claude_uses_ollama(self, tmp_stats, monkeypatch, capsys):
        """When the breaker is open, claude is NOT called; Ollama is used."""
        now = datetime.now(UTC)
        _stats_with_history(
            tmp_stats,
            [
                {
                    "provider": "claude",
                    "ok": False,
                    "ts": (now - timedelta(minutes=i)).isoformat(),
                }
                for i in range(6)
            ],
        )
        self._stdin(monkeypatch, "test prompt")
        with (
            patch(
                "sibyl.learning.claude_print_invoker.call_claude", return_value="never"
            ) as mock_claude,
            patch(
                "sibyl.learning.claude_print_invoker.call_ollama",
                return_value="ollama said",
            ),
        ):
            rc = ci_module.main([])
        assert rc == 0
        mock_claude.assert_not_called()
        captured = capsys.readouterr()
        assert captured.out == "ollama said"
        assert "circuit_open" in captured.err

    def test_circuit_open_no_fallback_returns_1(self, tmp_stats, monkeypatch, capsys):
        now = datetime.now(UTC)
        _stats_with_history(
            tmp_stats,
            [
                {
                    "provider": "claude",
                    "ok": False,
                    "ts": (now - timedelta(minutes=i)).isoformat(),
                }
                for i in range(6)
            ],
        )
        self._stdin(monkeypatch, "test prompt")
        with patch("sibyl.learning.claude_print_invoker.call_claude") as mock_claude:
            rc = ci_module.main(["--no-fallback"])
        assert rc == 1
        mock_claude.assert_not_called()
        captured = capsys.readouterr()
        assert "circuit_open_no_fallback" in captured.err

    def test_no_stdin_returns_3(self, tmp_stats, monkeypatch, capsys):
        # Simulate TTY stdin (no piped input).
        class _TTYStdin(io.StringIO):
            def isatty(self):
                return True

        monkeypatch.setattr("sys.stdin", _TTYStdin(""))
        rc = ci_module.main([])
        assert rc == 3

    def test_prompt_file_option_reads_from_file(self, tmp_stats, tmp_path, capsys):
        prompt_file = tmp_path / "p.txt"
        prompt_file.write_text("from-file prompt")
        with patch(
            "sibyl.learning.claude_print_invoker.call_claude",
            return_value="ok",
        ):
            rc = ci_module.main(["--prompt-file", str(prompt_file)])
        assert rc == 0
        assert capsys.readouterr().out == "ok"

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
import subprocess as _subprocess
from datetime import datetime as _dt

import pytest

from sibyl.claude_cli import Anthropic, ClaudeCliAuthError, ClaudeCliClient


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
        # Trading secrets never reach the CLI subprocess (the exact allowlist
        # is pinned in TestSubprocessEnvAllowlist below).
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


# ── throttle-aware pacing (#1895 T2c) ─────────────────────────────────────────
#
# Canary run 2 starved: 639/640 slots died at the 120s ceiling because the
# CLI transport had no throttle handling at all — a rate-limited call just
# burned the timeout and surfaced as an opaque RuntimeError. The policy
# below classifies each attempt (shared claude_classify rules), sleeps
# until the printed reset on rate_limit, backs off on overloaded, surfaces
# hard errors immediately, and only exhausts into the error the ITT
# taxonomy records as slot ERROR.


class _ScriptedPopen:
    """Each constructed instance plays the next scripted invocation.

    A script entry is either ("ok", returncode, stdout, stderr) or
    ("timeout", partial_stdout, partial_stderr): the first communicate()
    raises TimeoutExpired, the second (the reap after the kill) returns the
    partial output — matching the real Popen flow in _invoke.
    """

    def __init__(self, script: list):
        self._script = script
        self._idx = 0

    def __call__(self, *a, **kw):
        entry = self._script[self._idx]
        self._idx += 1
        return _ScriptedProc(entry)

    @property
    def calls(self) -> int:
        return self._idx


class _ScriptedProc:
    def __init__(self, entry):
        self._entry = entry
        self._communicates = 0
        self.returncode = None
        self.pid = 4242

    def communicate(self, input=None, timeout=None):  # noqa: A002
        self._communicates += 1
        if self._entry[0] == "timeout":
            if self._communicates == 1:
                raise _subprocess.TimeoutExpired(cmd="claude", timeout=timeout)
            self.returncode = -9
            return self._entry[1], self._entry[2]
        self.returncode = self._entry[1]
        return self._entry[2], self._entry[3]

    def kill(self):
        pass


_OK_ENVELOPE = (
    '{"type":"result","subtype":"success","is_error":false,'
    '"result":"{\\"nu\\": 5.0, \\"scale_mult\\": 1.0, \\"shift_sd\\": 0.0}",'
    '"usage":{"input_tokens":100,"output_tokens":30}}'
)
_RATE_LIMIT_ENVELOPE = (
    '{"type":"result","subtype":"error_during_execution","is_error":true,'
    '"result":"Claude usage limit reached. Your limit will reset at 3pm.","usage":{}}'
)


def _throttled_client(monkeypatch, script, **policy_kw):
    from sibyl.claude_cli import ThrottlePolicy

    popen = _ScriptedPopen(script)
    monkeypatch.setattr("subprocess.Popen", popen)
    monkeypatch.setattr("os.killpg", lambda *a, **kw: None, raising=False)
    monkeypatch.setattr("os.getpgid", lambda pid: pid, raising=False)
    sleeps: list[float] = []
    policy_kw.setdefault("sleep_fn", sleeps.append)
    policy_kw.setdefault("now_fn", lambda: _dt(2026, 8, 20, 12, 0, 0))
    policy_kw.setdefault("jitter_fn", lambda: 0.0)
    client = ClaudeCliClient(throttle_policy=ThrottlePolicy(**policy_kw))
    return client, popen, sleeps


def _create(client):
    return client.messages.create(
        model="claude-sonnet-5",
        max_tokens=200,
        messages=[{"role": "user", "content": "propose"}],
    )


class TestThrottlePolicy:
    def test_a_rate_limited_call_sleeps_until_the_printed_reset_then_retries(self, monkeypatch):
        """'resets at 3pm' from a 12:00 clock = 10800s — the sleep is the
        parsed reset, not a blind backoff, and the retry then succeeds."""
        client, popen, sleeps = _throttled_client(
            monkeypatch,
            [("ok", 1, _RATE_LIMIT_ENVELOPE, ""), ("ok", 0, _OK_ENVELOPE, "")],
            max_attempts=3,
        )
        reply = _create(client)
        assert '"nu"' in reply.content[0].text
        assert popen.calls == 2
        assert sleeps == [10800.0]

    def test_an_overloaded_call_backs_off_and_retries(self, monkeypatch):
        client, popen, sleeps = _throttled_client(
            monkeypatch,
            [("ok", 1, "", "API Error: 529 overloaded_error"), ("ok", 0, _OK_ENVELOPE, "")],
            max_attempts=3,
        )
        reply = _create(client)
        assert '"nu"' in reply.content[0].text
        assert sleeps == [30.0], "first overload backoff rung, no reset parse"

    def test_a_hard_error_surfaces_immediately_without_retry_or_sleep(self, monkeypatch):
        env = (
            '{"type":"result","subtype":"error","is_error":true,'
            '"result":"Credit balance is too low","usage":{}}'
        )
        client, popen, sleeps = _throttled_client(monkeypatch, [("ok", 1, env, "")], max_attempts=5)
        with pytest.raises(RuntimeError, match="hard error"):
            _create(client)
        assert popen.calls == 1
        assert sleeps == []

    def test_retries_exhausted_raises_the_error_the_slot_records(self, monkeypatch):
        client, popen, sleeps = _throttled_client(
            monkeypatch,
            [("ok", 1, _RATE_LIMIT_ENVELOPE, "")] * 3,
            max_attempts=3,
        )
        with pytest.raises(RuntimeError, match="3 attempts"):
            _create(client)
        assert popen.calls == 3
        assert len(sleeps) == 2, "no sleep after the final attempt"

    def test_a_timeout_with_rate_limit_shaped_partial_output_sleeps_to_reset(self, monkeypatch):
        """The mute-CLI trap: run 2's calls died at the ceiling with their
        rate-limit message unread. The kill path must CAPTURE the partial
        output and classify it — a rate-limit-shaped partial is a rate
        limit, not an opaque timeout."""
        partial = "Claude usage limit reached. Your limit will reset at 3pm."
        client, popen, sleeps = _throttled_client(
            monkeypatch,
            [("timeout", partial, ""), ("ok", 0, _OK_ENVELOPE, "")],
            max_attempts=3,
        )
        reply = _create(client)
        assert '"nu"' in reply.content[0].text
        assert sleeps == [10800.0]

    def test_a_mute_timeout_is_retryable_with_backoff_not_a_reset_sleep(self, monkeypatch):
        client, popen, sleeps = _throttled_client(
            monkeypatch,
            [("timeout", "", ""), ("ok", 0, _OK_ENVELOPE, "")],
            max_attempts=3,
        )
        reply = _create(client)
        assert '"nu"' in reply.content[0].text
        assert sleeps == [30.0], "mute timeout takes the overload ladder"

    def test_the_reset_sleep_is_capped(self, monkeypatch):
        env = (
            '{"type":"result","subtype":"error_during_execution","is_error":true,'
            '"result":"Claude usage limit reached. Your limit will reset in 9 hours.","usage":{}}'
        )
        client, popen, sleeps = _throttled_client(
            monkeypatch,
            [("ok", 1, env, ""), ("ok", 0, _OK_ENVELOPE, "")],
            max_attempts=3,
            reset_sleep_cap_s=7200.0,
        )
        _create(client)
        assert sleeps == [7200.0], "a parse bug or a week-long reset must not hang the run"

    def test_without_a_policy_a_timeout_still_raises_immediately(self, monkeypatch):
        popen = _ScriptedPopen([("timeout", "", "")])
        monkeypatch.setattr("subprocess.Popen", popen)
        monkeypatch.setattr("os.killpg", lambda *a, **kw: None, raising=False)
        monkeypatch.setattr("os.getpgid", lambda pid: pid, raising=False)
        client = ClaudeCliClient()
        with pytest.raises(RuntimeError, match="timed out"):
            _create(client)
        assert popen.calls == 1


class TestErrorEdge:
    """Mechanical instrument-edge rules (#1895 T2, amendment §4.3): what the
    transport can prove broken must raise — never flow onward as content the
    caller might parse. Applies to ALL claude_cli callers, policy or not."""

    def test_an_error_envelope_on_a_CLEAN_exit_raises(self, monkeypatch):
        """Exit 0 with is_error:true used to return the error prose as
        content — the generator would then raise InvalidArtifact and a
        transport fault masqueraded as model garbage."""
        env = (
            '{"type":"result","subtype":"error_during_execution","is_error":true,'
            '"result":"Internal error occurred","usage":{}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        client = ClaudeCliClient()
        with pytest.raises(RuntimeError):
            _create(client)

    def test_an_empty_result_on_a_clean_exit_raises(self, monkeypatch):
        fake = _FakePopen(returncode=0, stdout='{"type":"result","result":"","usage":{}}')
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        client = ClaudeCliClient()
        with pytest.raises(RuntimeError, match="empty"):
            _create(client)

    def test_a_TRULY_truncated_reply_raises_under_strict_budget(self, monkeypatch):
        """Truncation = the envelope's own stop_reason, NEVER token
        arithmetic. Canary run-3 attempt 2 burned 15 of 18 slots on the
        prior check (output_tokens >= max_tokens): the CLI does not enforce
        the SDK-shape max_tokens AT ALL, so complete-but-verbose replies
        (218-748 tokens vs the decorative 200) were killed as 'truncated'.
        Only the API's own max_tokens stop_reason proves a cut reply."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"{\\"nu\\": 5.0, \\"scale_mult\\":",'
            '"stop_reason":"max_tokens",'
            '"usage":{"input_tokens":100,"output_tokens":4096}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        client = ClaudeCliClient(strict_budget=True)
        with pytest.raises(RuntimeError, match="truncated"):
            _create(client)

    def test_a_long_but_COMPLETE_reply_returns_even_under_strict_budget(self, monkeypatch):
        """The attempt-2 false-ERROR, pinned: output_tokens far above the
        caller's nominal max_tokens with stop_reason end_turn is a COMPLETE
        reply — it must flow to the parser (where verbose non-JSON becomes
        INVALID_ARTIFACT, a legitimate model-side observation)."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"Here is my reasoning... {\\"nu\\": 5.0, \\"scale_mult\\": 1.0, \\"shift_sd\\": 0.0}",'
            '"stop_reason":"end_turn",'
            '"usage":{"input_tokens":100,"output_tokens":748}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        client = ClaudeCliClient(strict_budget=True)
        reply = _create(client)
        assert "nu" in reply.content[0].text

    def test_context_window_truncation_also_raises_under_strict(self, monkeypatch):
        """Anthropic defines model_context_window_exceeded as the OTHER
        truncation stop (panel round 2) — a cut is a cut."""
        env = ('{"type":"result","subtype":"success","is_error":false,"result":"{\\"nu\\": 5',)
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"{\\"nu\\": 5.0",'
            '"stop_reason":"model_context_window_exceeded","usage":{}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError, match="truncated"):
            _create(ClaudeCliClient(strict_budget=True))

    def test_a_MISSING_stop_reason_fails_closed_under_strict(self, monkeypatch):
        """The panel's sharpest round-2 catch (3 legs): attempt 2 burned on an
        unverified envelope assumption, and the replacement ASSUMED
        stop_reason is always present — if a CLI version omits it, truncation
        detection silently never fires, forever. Strict mode fails CLOSED: a
        success envelope without a recognizable stop_reason is an instrument
        fault, never model output."""
        env = '{"type":"result","subtype":"success","is_error":false,"result":"{}","usage":{}}'
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError, match="stop_reason"):
            _create(ClaudeCliClient(strict_budget=True))

    def test_an_UNRECOGNIZED_stop_reason_fails_closed_under_strict(self, monkeypatch):
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"{}","stop_reason":"pause_turn","usage":{}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError, match="stop_reason"):
            _create(ClaudeCliClient(strict_budget=True))

    def test_raw_text_output_fails_closed_under_strict(self, monkeypatch):
        """Strict clients parse structured artifacts; an unparseable envelope
        is definitionally a harness fault. Prose clients keep the raw-text
        fallback (older CLI compatibility), pinned below."""
        fake = _FakePopen(returncode=0, stdout="Plain text, no JSON envelope.")
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError, match="envelope"):
            _create(ClaudeCliClient(strict_budget=True))

    def test_raw_text_fallback_survives_for_DEFAULT_clients(self, monkeypatch):
        fake = _FakePopen(returncode=0, stdout="Plain text, no JSON envelope.")
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        reply = _create(ClaudeCliClient())
        assert "Plain text" in reply.content[0].text

    def test_a_refusal_flows_through_as_content_under_strict(self, monkeypatch):
        """stop_reason 'refusal' is a COMPLETE model response (the canary's
        primary observation class): it must reach the parser, where non-JSON
        becomes INVALID_ARTIFACT — model-side, never instrument ERROR."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"I cannot propose parameters for this.",'
            '"stop_reason":"refusal","usage":{}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        reply = _create(ClaudeCliClient(strict_budget=True))
        assert "cannot propose" in reply.content[0].text

    def test_truncation_reports_before_the_empty_check(self, monkeypatch):
        """A max_tokens cut that emitted zero payload tokens must say
        TRUNCATED, not 'empty reply' — the diagnosis rides the message."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"","stop_reason":"max_tokens","usage":{}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError, match="truncated"):
            _create(ClaudeCliClient(strict_budget=True))

    def test_stop_reason_is_propagated_to_the_response(self, monkeypatch):
        """The SDK shape promises stop_reason; hardcoding end_turn would hide
        a clipped reply from prose callers that check it (panel round 2)."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"a summary cut mid-sen","stop_reason":"max_tokens","usage":{}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        reply = _create(ClaudeCliClient())
        assert reply.stop_reason == "max_tokens"

    def test_a_truncated_reply_still_returns_for_DEFAULT_clients(self, monkeypatch):
        """The opt-in gate itself, pinned: a prose caller (digest, analyst)
        whose reply was genuinely cut at the budget WANTS the clipped text —
        only strict (structured-output) clients turn truncation into an
        error."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"a summary cut mid-sen",'
            '"stop_reason":"max_tokens",'
            '"usage":{"input_tokens":100,"output_tokens":4096}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        reply = _create(ClaudeCliClient())
        assert "summary" in reply.content[0].text

    def test_a_cap_filled_prose_reply_still_returns_for_default_clients(self, monkeypatch):
        """The blast-radius pin: an analyst digest that fills its budget gets
        its (clipped) prose back, exactly as before this PR."""
        env = (
            '{"type":"result","subtype":"success","is_error":false,'
            '"result":"a long summary that used every token",'
            '"usage":{"input_tokens":100,"output_tokens":200}}'
        )
        fake = _FakePopen(returncode=0, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        client = ClaudeCliClient()
        reply = _create(client)
        assert "summary" in reply.content[0].text

    def test_the_default_clock_is_LOCAL_naive_time(self):
        """The CLI prints reset times as LOCAL wall-clock ("resets at 3pm").
        A UTC clock misreads that by the UTC offset — on an EDT host "3pm"
        became 11am-local, already past, +1 day, capped sleep (2 legs). The
        policy clock must live in the same frame as the CLI's prose."""
        from sibyl.claude_cli import ThrottlePolicy

        assert ThrottlePolicy().now_fn().tzinfo is None

    def test_zero_attempts_is_refused_at_construction(self):
        from sibyl.claude_cli import ThrottlePolicy

        with pytest.raises(ValueError, match="max_attempts"):
            ThrottlePolicy(max_attempts=0)


class TestBareMode:
    """Run-3 attempt-1 discovery: `claude --print` from a project directory is
    an AGENTIC session — it loads the repo's CLAUDE.md (+ user memory + MCP)
    as system context and the model can wander multiple tool-using turns
    (observed: num_turns=4, 46s, and a flat refusal to answer). For the RSI
    canary that is BOTH the starvation mechanism (wandering past the 120s
    ceiling reads as a mute timeout) AND a market-blindness violation (the
    trading system's context loaded into a pre-registered market-blind
    generator). `bare=True` makes the call a true model query."""

    def _capture(self, monkeypatch, **client_kw):
        captured: dict = {}

        class _Proc:
            returncode = None
            pid = 4242

            def communicate(self, input=None, timeout=None):  # noqa: A002
                self.returncode = 0
                return '{"type":"result","result":"ABSTAIN","usage":{}}', ""

        def _popen(cmd, **kw):
            captured["cmd"] = cmd
            captured["kw"] = kw
            return _Proc()

        monkeypatch.setattr("subprocess.Popen", _popen)
        client = ClaudeCliClient(**client_kw)
        _create(client)
        return captured

    def test_bare_mode_disables_tools_settings_mcp_memory_and_plan_framing(self, monkeypatch):
        """The FULL isolation recipe, verified live on the deploy host (probe:
        result NONE, num_turns 1, cache_creation 1308): tools off, setting
        sources off, an explicitly EMPTY mcp-config (panel: strict alone only
        restricts to --mcp-config servers), auto-memory disabled (panel HIGH,
        confirmed live: user MEMORY.md leaked straight through
        --setting-sources ""), and NO plan-mode system framing."""
        cap = self._capture(monkeypatch, bare=True)
        cmd = cap["cmd"]
        assert "--tools" in cmd and cmd[cmd.index("--tools") + 1] == ""
        assert "--setting-sources" in cmd and cmd[cmd.index("--setting-sources") + 1] == ""
        assert "--strict-mcp-config" in cmd
        assert "--mcp-config" in cmd
        assert cmd[cmd.index("--mcp-config") + 1] == '{"mcpServers":{}}'
        assert "--permission-mode" not in cmd, "plan mode injects its own framing"
        assert cap["kw"]["env"].get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1"

    def test_default_mode_is_unchanged(self, monkeypatch):
        cap = self._capture(monkeypatch)
        assert "--tools" not in cap["cmd"]
        assert "--setting-sources" not in cap["cmd"]
        assert "--permission-mode" in cap["cmd"], "agentic callers keep plan mode"
        assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" not in cap["kw"]["env"]

    def test_bare_mode_enforces_single_turn_from_the_envelope(self, monkeypatch):
        """Panel (5 legs): single-turn must be MEASURED, not assumed — the
        wandering mechanism burned two runs while presenting as mute
        timeouts. A bare reply whose envelope says num_turns != 1 is an
        instrument fault, never model output."""

        class _Proc:
            returncode = None
            pid = 4242

            def communicate(self, input=None, timeout=None):  # noqa: A002
                self.returncode = 0
                return (
                    '{"type":"result","result":"ABSTAIN","num_turns":3,"usage":{}}',
                    "",
                )

        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: _Proc())
        with pytest.raises(RuntimeError, match="num_turns"):
            _create(ClaudeCliClient(bare=True))
        # An agentic (non-bare) caller with multiple turns is NORMAL:
        reply = _create(ClaudeCliClient())
        assert reply.content[0].text == "ABSTAIN"

    def test_cwd_reaches_the_subprocess(self, monkeypatch, tmp_path):
        cap = self._capture(monkeypatch, cwd=str(tmp_path))
        assert cap["kw"].get("cwd") == str(tmp_path)

    def test_default_cwd_is_inherited_not_forced(self, monkeypatch):
        cap = self._capture(monkeypatch)
        assert cap["kw"].get("cwd") is None


# ── subprocess env allowlist: the CLI's own credential passes, nothing else ──
#
# 2026-10-19 (digest 401): the allowlist was {PATH, HOME, TERM}, so the
# CLAUDE_CODE_OAUTH_TOKEN in /etc/sibyl/env never reached the CLI and it fell
# back to ~/.claude/.credentials.json, which expired 2026-09-13. Every
# claude_cli caller on gmk (supervisor digest, verdict shepherd) 401'd. The
# token is the CLI's own subscription credential; the API-key names stay OUT
# (they would bill the per-call API), as does every other secret.

_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
_API_KEY_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY")


def _captured_env(monkeypatch, *, bare: bool = False) -> dict[str, str]:
    fake = _FakePopen(stdout='{"type":"result","result":"ok","usage":{}}')
    captured: dict[str, dict[str, str]] = {}

    def fake_popen(cmd, **kwargs):
        captured["env"] = kwargs.get("env")
        return fake

    monkeypatch.setattr("subprocess.Popen", fake_popen)
    ClaudeCliClient(bare=bare).messages.create(
        model="x", max_tokens=10, messages=[{"role": "user", "content": "hi"}]
    )
    return captured["env"]


class TestSubprocessEnvAllowlist:
    def test_oauth_token_reaches_the_cli(self, monkeypatch):
        monkeypatch.setenv(_TOKEN, "sk-ant-oat01-test-token")
        env = _captured_env(monkeypatch)
        assert env.get(_TOKEN) == "sk-ant-oat01-test-token"

    def test_oauth_token_reaches_the_cli_in_bare_mode(self, monkeypatch):
        monkeypatch.setenv(_TOKEN, "sk-ant-oat01-test-token")
        env = _captured_env(monkeypatch, bare=True)
        assert env.get(_TOKEN) == "sk-ant-oat01-test-token"
        assert env.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY") == "1"

    def test_api_key_names_never_reach_the_cli(self, monkeypatch):
        """Must-SURVIVE control: the token pass-through is not a widening."""
        monkeypatch.setenv(_TOKEN, "tok")
        for name in _API_KEY_NAMES:
            monkeypatch.setenv(name, f"secret-{name}")
        env = _captured_env(monkeypatch)
        for name in _API_KEY_NAMES:
            assert name not in env, name

    def test_exact_key_set_with_token(self, monkeypatch):
        """An exact set, not a membership check: any added name is a leak.
        Neighbouring credential names the CLI also reads stay out."""
        monkeypatch.delenv("USER", raising=False)  # the USER case is pinned below
        monkeypatch.setenv(_TOKEN, "tok")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR", "3")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
        monkeypatch.setenv("ALPACA_API_KEY", "secret-alpaca")
        monkeypatch.setenv("KALSHI_PRIVATE_KEY", "secret-kalshi")
        assert set(_captured_env(monkeypatch)) == {"PATH", "HOME", "TERM", _TOKEN}
        assert set(_captured_env(monkeypatch, bare=True)) == {
            "PATH",
            "HOME",
            "TERM",
            _TOKEN,
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        }

    def test_path_home_term_unchanged(self, monkeypatch):
        monkeypatch.setenv("PATH", "/opt/x/bin:/usr/bin")
        monkeypatch.setenv("HOME", "/home/someone")
        monkeypatch.setenv("TERM", "xterm-256color")
        for token in (None, "tok"):
            if token is None:
                monkeypatch.delenv(_TOKEN, raising=False)
            else:
                monkeypatch.setenv(_TOKEN, token)
            env = _captured_env(monkeypatch)
            assert env["PATH"] == "/opt/x/bin:/usr/bin"
            assert env["HOME"] == "/home/someone"
            assert env["TERM"] == "dumb"

    def test_path_default_when_unset(self, monkeypatch):
        monkeypatch.delenv("PATH", raising=False)
        monkeypatch.delenv("HOME", raising=False)
        env = _captured_env(monkeypatch)
        assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"
        assert env["HOME"] == ""

    @pytest.mark.parametrize("value", [None, ""])
    def test_missing_or_empty_token_adds_nothing(self, monkeypatch, value):
        monkeypatch.delenv("USER", raising=False)
        if value is None:
            monkeypatch.delenv(_TOKEN, raising=False)
        else:
            monkeypatch.setenv(_TOKEN, value)
        assert set(_captured_env(monkeypatch)) == {"PATH", "HOME", "TERM"}
        assert set(_captured_env(monkeypatch, bare=True)) == {
            "PATH",
            "HOME",
            "TERM",
            "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        }

    # 2026-10-20 (hunt cycle 1, ClaudeCliAuthError on the Mac): `claude auth
    # status` under env -i PATH HOME TERM -> loggedIn=false; + USER -> true.
    # The macOS keychain login is keyed on USER (LOGNAME / CLAUDE_CONFIG_DIR
    # alone do not restore it), so USER passes; the secrets still do not.
    @pytest.mark.parametrize("bare", [False, True])
    def test_user_reaches_the_cli_and_secrets_do_not(self, monkeypatch, bare):
        monkeypatch.delenv(_TOKEN, raising=False)
        monkeypatch.setenv("USER", "someone")
        monkeypatch.setenv("KALSHI_API_KEY", "sentinel-kalshi")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sentinel-anthropic")
        monkeypatch.setenv("LOGNAME", "someone")
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/elsewhere")
        env = _captured_env(monkeypatch, bare=bare)
        assert env.get("USER") == "someone"
        for name in ("KALSHI_API_KEY", "ANTHROPIC_API_KEY", "LOGNAME", "CLAUDE_CONFIG_DIR"):
            assert name not in env, name
        assert "sentinel-kalshi" not in env.values()
        assert "sentinel-anthropic" not in env.values()
        expected = {"PATH", "HOME", "TERM", "USER"}
        if bare:
            expected.add("CLAUDE_CODE_DISABLE_AUTO_MEMORY")
        assert set(env) == expected

    def test_user_does_not_displace_the_token(self, monkeypatch):
        monkeypatch.setenv(_TOKEN, "tok")
        monkeypatch.setenv("USER", "someone")
        assert set(_captured_env(monkeypatch)) == {"PATH", "HOME", "TERM", "USER", _TOKEN}

    def test_unset_user_adds_nothing(self, monkeypatch):
        monkeypatch.delenv(_TOKEN, raising=False)
        monkeypatch.delenv("USER", raising=False)
        assert set(_captured_env(monkeypatch)) == {"PATH", "HOME", "TERM"}


# ── auth failures are typed, so a silent-fallback caller can surface them ──

_ENVELOPE_401 = (
    '{"type":"result","subtype":"success","is_error":true,"api_error_status":401,'
    '"result":"Failed to authenticate. API Error: 401 OAuth access token has expired",'
    '"usage":{}}'
)


class TestAuthErrorTyping:
    @pytest.mark.parametrize("rc", [1, 0])
    def test_a_401_envelope_raises_the_auth_error(self, monkeypatch, rc):
        fake = _FakePopen(returncode=rc, stdout=_ENVELOPE_401)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError) as exc:
            _create(ClaudeCliClient())
        assert isinstance(exc.value, RuntimeError)  # existing catches still hold
        if rc:
            assert str(exc.value).startswith("claude CLI exited 1:")

    def test_a_403_status_alone_is_auth(self, monkeypatch):
        env = '{"type":"result","is_error":true,"api_error_status":403,"result":"nope"}'
        fake = _FakePopen(returncode=1, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError):
            _create(ClaudeCliClient())

    @pytest.mark.parametrize(
        "stderr",
        [
            "Not logged in. Please run /login",
            "Failed to authenticate. API Error: 401",
            "OAuth access token has expired",
        ],
    )
    def test_a_stderr_only_auth_failure_is_auth(self, monkeypatch, stderr):
        """No envelope to read a status from; the CLI's own wording decides —
        and it wins over "api error", which is also an overload pattern."""
        fake = _FakePopen(returncode=1, stdout="", stderr=stderr)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError):
            _create(ClaudeCliClient())

    def test_policy_path_does_not_retry_a_stderr_only_auth_failure(self, monkeypatch):
        stderr = "Failed to authenticate. API Error: 401 OAuth access token has expired"
        client, popen, sleeps = _throttled_client(
            monkeypatch, [("ok", 1, "", stderr), ("ok", 0, _OK_ENVELOPE, "")]
        )
        with pytest.raises(ClaudeCliAuthError):
            _create(client)
        assert popen.calls == 1
        assert sleeps == []

    @pytest.mark.parametrize(
        "stdout",
        [
            '{"type":"result","is_error":true,"api_error_status":529,"result":"Overloaded"}',
            '{"type":"result","is_error":true,"api_error_status":429,"result":"rate limited"}',
            '{"type":"result","is_error":true,"api_error_status":500,"result":"boom"}',
        ],
    )
    def test_a_transient_error_is_NOT_auth(self, monkeypatch, stdout):
        """Must-survive control: a transient failure keeps the plain type."""
        fake = _FakePopen(returncode=1, stdout=stdout)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError) as exc:
            _create(ClaudeCliClient())
        assert not isinstance(exc.value, ClaudeCliAuthError)

    def test_policy_path_raises_the_auth_error_without_retrying(self, monkeypatch):
        client, popen, sleeps = _throttled_client(
            monkeypatch, [("ok", 1, _ENVELOPE_401, ""), ("ok", 0, _OK_ENVELOPE, "")]
        )
        with pytest.raises(ClaudeCliAuthError, match="hard error"):
            _create(client)
        assert popen.calls == 1
        assert sleeps == []


# ── panel r1 fold (2026-10-19): the auth classifier reads CLI text, not prose ─


class TestAuthClassifierScope:
    def test_model_prose_in_a_NON_error_envelope_is_not_auth(self, monkeypatch):
        """Must-not-page control: a failed run whose envelope is NOT an error
        carries the model's own words in ``result``; a digest that mentions a
        venue login must not fail the unit as a credential outage."""
        env = (
            '{"type":"result","is_error":false,'
            '"result":"Kalshi feed: user not logged in; oauth access token rotated"}'
        )
        fake = _FakePopen(returncode=1, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError) as exc:
            _create(ClaudeCliClient())
        assert not isinstance(exc.value, ClaudeCliAuthError)

    def test_cli_wording_in_an_ERROR_envelope_is_auth(self, monkeypatch):
        """The other side of the scope: an is_error envelope's result IS the
        CLI's text, so its auth wording still decides (no status field)."""
        env = '{"type":"result","is_error":true,"result":"Not logged in · Please run /login"}'
        fake = _FakePopen(returncode=1, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError):
            _create(ClaudeCliClient())

    @pytest.mark.parametrize("stderr", ["API Error: 403 Forbidden", "api error 401"])
    def test_a_bare_api_error_status_on_stderr_is_auth(self, monkeypatch, stderr):
        """No gmk wording, only the status: still auth (it also matches the
        overload pattern "api error", which must not win)."""
        fake = _FakePopen(returncode=1, stdout="", stderr=stderr)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError):
            _create(ClaudeCliClient())

    @pytest.mark.parametrize(
        "stderr", ["API Error: 4010 weird", "API Error: 500", "API Error: 429", "API Error: 400"]
    )
    def test_a_non_auth_api_error_status_is_not_auth(self, monkeypatch, stderr):
        fake = _FakePopen(returncode=1, stdout="", stderr=stderr)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(RuntimeError) as exc:
            _create(ClaudeCliClient())
        assert not isinstance(exc.value, ClaudeCliAuthError)

    @pytest.mark.parametrize("status", ['"401"', '"403"'])
    def test_a_string_typed_auth_status_is_auth(self, monkeypatch, status):
        env = f'{{"type":"result","is_error":true,"api_error_status":{status},"result":"x"}}'
        fake = _FakePopen(returncode=1, stdout=env)
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError):
            _create(ClaudeCliClient())

    def test_exact_key_set_with_token_in_bare_mode(self, monkeypatch):
        monkeypatch.delenv("USER", raising=False)
        monkeypatch.setenv(_TOKEN, "tok")
        monkeypatch.setenv("ALPACA_API_KEY", "secret")
        for name in _API_KEY_NAMES:
            monkeypatch.setenv(name, f"secret-{name}")
        env = _captured_env(monkeypatch, bare=True)
        assert set(env) == {"PATH", "HOME", "TERM", _TOKEN, "CLAUDE_CODE_DISABLE_AUTO_MEMORY"}

    def test_non_json_stdout_is_cli_text_and_is_scanned(self, monkeypatch):
        """Plain (non-envelope) stdout is the CLI talking, not the model."""
        fake = _FakePopen(returncode=1, stdout="Failed to authenticate. API Error: 401", stderr="")
        monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: fake)
        with pytest.raises(ClaudeCliAuthError):
            _create(ClaudeCliClient())

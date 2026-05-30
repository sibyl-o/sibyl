"""Claude Code CLI backend as drop-in for `anthropic.Anthropic`.

Sibyl supports two routing modes for Claude calls:

1. **CLI mode (default)** — invokes the `claude` binary via subprocess.
   Billed against the operator's **Claude Code subscription** (Max / Pro)
   instead of the per-call API. Zero per-invocation cost up to the
   subscription quota.

2. **API mode** — uses the ``anthropic`` SDK with ``ANTHROPIC_API_KEY``.
   Per-call billed. Operator opts in with ``SIBYL_CLAUDE_BACKEND=api``.

The CLI mode targets the exact SDK shape callers already use:

.. code-block:: python

    from sibyl.claude_cli import Anthropic  # drop-in for anthropic.Anthropic
    client = Anthropic(api_key="ignored-in-cli-mode")
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )
    text = resp.content[0].text
    tokens_in = resp.usage.input_tokens

So any existing caller can migrate by swapping::

    import anthropic
    self._client = anthropic.Anthropic(api_key=api_key)

for::

    from sibyl.claude_cli import Anthropic
    self._client = Anthropic(api_key=api_key)

and nothing else changes.

**Requirements (CLI mode)**
- ``claude`` binary on PATH (override with ``SIBYL_CLAUDE_CLI_BIN``).
- An authenticated Claude Code session (``claude login`` once; auth is
  cached under ``~/.claude/``).
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class _CliUsage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class _CliTextBlock:
    text: str
    type: str = "text"


@dataclass
class _CliResponse:
    content: list[_CliTextBlock]
    usage: _CliUsage = field(default_factory=_CliUsage)
    model: str = ""
    stop_reason: str = "end_turn"


class _MessagesProxy:
    """Exposes ``.create(model=, max_tokens=, messages=, ...)`` on the client."""

    def __init__(self, client: ClaudeCliClient) -> None:
        self._client = client

    def create(
        self,
        *,
        model: str,
        max_tokens: int = 4096,
        messages: list[dict[str, Any]],
        temperature: float = 0.0,
        system: str | None = None,
        **_kwargs: Any,
    ) -> _CliResponse:
        return self._client._invoke(
            model=model,
            max_tokens=max_tokens,
            messages=messages,
            temperature=temperature,
            system=system,
        )


class ClaudeCliClient:
    """Drop-in ``anthropic.Anthropic``-shaped client that shells out to ``claude``.

    The CLI binary handles auth via the user's Max/Pro subscription. This
    class does NOT consume ``api_key``; it accepts the kwarg only to match
    the SDK signature so existing callers migrate with a one-line swap.
    """

    def __init__(self, api_key: str | None = None, **_kwargs: Any) -> None:
        self._binary = os.environ.get("SIBYL_CLAUDE_CLI_BIN", "claude")
        self._timeout = float(os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT", "120"))
        self.messages = _MessagesProxy(self)

    # -- internal --------------------------------------------------------

    def _flatten_prompt(
        self,
        messages: list[dict[str, Any]],
        system: str | None,
    ) -> str:
        parts: list[str] = []
        if system:
            parts.append(f"# System instructions\n{system}\n")
        for m in messages:
            role = (m.get("role") or "user").capitalize()
            content = m.get("content", "")
            if isinstance(content, list):
                # Anthropic multi-modal content blocks — flatten text parts.
                content = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
            parts.append(f"# {role}\n{content}")
        return "\n\n".join(parts)

    def _invoke(
        self,
        *,
        model: str,
        max_tokens: int,
        messages: list[dict[str, Any]],
        temperature: float,
        system: str | None,
    ) -> _CliResponse:
        prompt = self._flatten_prompt(messages, system)
        # Use JSON output format so we can read usage + result cleanly.
        # --permission-mode plan keeps the CLI from writing to the
        # filesystem during automated runs (it's advisory only; the
        # agent can still produce text output).
        cmd = [
            self._binary,
            "--print",
            "--output-format",
            "json",
            "--permission-mode",
            "plan",
        ]
        # Pass caller's requested model through. The CLI honors this even
        # under a Max subscription; Haiku invocations are ~2-5× cheaper
        # on quota than Opus, which matters when the analyst digest fires
        # daily on a cron.
        if model:
            cmd.extend(["--model", model])
        # Scrub environment so a compromised prompt can't exfiltrate
        # secrets (ALPACA_*, KALSHI_*, etc.). PATH + HOME are all the CLI
        # needs to locate its config + binaries.
        safe_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", ""),
            "TERM": "dumb",
        }
        # start_new_session=True puts claude in its own process group so a
        # timeout can SIGKILL the WHOLE tree, not just the direct child. A
        # plain subprocess.run(timeout=) reaps only the child; claude's helper
        # processes keep the stdout pipe open, so communicate() then blocks
        # past the timeout — the hang that wedged the autonomous
        # prompt-optimize consume (2026-05-29 gmk smoke test).
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=safe_env,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"claude CLI binary not found at {self._binary!r}; "
                "set SIBYL_CLAUDE_CLI_BIN or install the claude CLI"
            ) from exc
        try:
            out, err = proc.communicate(input=prompt, timeout=self._timeout)
        except subprocess.TimeoutExpired as exc:
            # SIGKILL the whole group, then reap so the pipe closes and we
            # don't leak a zombie (communicate returns promptly once dead).
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                pass
            raise RuntimeError(f"claude CLI timed out after {self._timeout}s") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"claude CLI exited {proc.returncode}: {(err or '')[:500]}")

        stdout = (out or "").strip()
        text = stdout
        usage = _CliUsage()
        try:
            data = json.loads(stdout)
            # Claude Code JSON envelope: {"type": "result", "result": "...",
            # "usage": {"input_tokens": N, "output_tokens": N}, ...}
            if isinstance(data, dict) and "result" in data:
                text = str(data.get("result", ""))
                usage_data = data.get("usage") or {}
                usage = _CliUsage(
                    input_tokens=int(usage_data.get("input_tokens", 0)),
                    output_tokens=int(usage_data.get("output_tokens", 0)),
                )
        except (json.JSONDecodeError, ValueError):
            # CLI returned raw text — treat the whole stdout as the result.
            # This happens on older claude versions without --output-format.
            logger.debug("claude CLI returned non-JSON stdout; using raw text")

        return _CliResponse(
            content=[_CliTextBlock(text=text)],
            usage=usage,
            model=model,
        )


def Anthropic(api_key: str | None = None, **kwargs: Any) -> Any:
    """Factory function — drop-in replacement for ``anthropic.Anthropic``.

    Routing:
    - ``SIBYL_CLAUDE_BACKEND=cli`` (default) → returns ``ClaudeCliClient``.
    - ``SIBYL_CLAUDE_BACKEND=api`` → returns the SDK client (requires
      the ``anthropic`` package and ``ANTHROPIC_API_KEY``).

    The ``api_key`` kwarg is preserved for signature compatibility; it
    is ignored in CLI mode (the CLI authenticates via ~/.claude/).
    """
    backend = os.environ.get("SIBYL_CLAUDE_BACKEND", "cli").lower()
    if backend == "api":
        import anthropic

        return anthropic.Anthropic(api_key=api_key or os.environ.get("ANTHROPIC_API_KEY", ""))
    return ClaudeCliClient(api_key=api_key, **kwargs)

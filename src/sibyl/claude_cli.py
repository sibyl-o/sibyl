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
- An authenticated Claude Code session: ``CLAUDE_CODE_OAUTH_TOKEN`` (a
  ``claude setup-token`` credential, in ``/etc/sibyl/env`` on gmk) when it is
  set, otherwise the login cached under ``~/.claude/``.

**The subprocess env is an allowlist** (``_invoke``): PATH, HOME, TERM, USER
(when set) and the CLI's own subscription credential ``CLAUDE_CODE_OAUTH_TOKEN`` — nothing
else. A compromised prompt must not reach trading secrets (ALPACA_*,
KALSHI_*, …), and the API-key names (``ANTHROPIC_API_KEY`` & co.) stay out
because they would switch the CLI to per-call API billing. An auth failure
raises :class:`ClaudeCliAuthError` (a ``RuntimeError``) so a caller can tell a
credential that will not self-heal from a transient model error.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import signal
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sibyl.claude_classify import (
    _AUTH_PATTERNS,
    _matches,
    classify_outcome,
    compute_sleep,
    parse_reset_seconds,
)

logger = logging.getLogger(__name__)

# The envelope's own truncation statements (Anthropic defines both) and the
# terminal states a STRICT structured-output caller accepts as complete.
_TRUNCATION_STOP_REASONS = frozenset({"max_tokens", "model_context_window_exceeded"})
_STRICT_ACCEPT_STOP_REASONS = frozenset({"end_turn", "refusal"})

#: The CLI's own subscription credential — the ONLY name passed through to the
#: subprocess beyond PATH/HOME/TERM. Without it the CLI falls back to
#: ``~/.claude/.credentials.json``; on gmk that login expired 2026-09-13 with no
#: refresh token, and every caller of this module 401'd (2026-10-19 diagnosis).
_CLI_CREDENTIAL_ENV = "CLAUDE_CODE_OAUTH_TOKEN"

#: Auth phrases the CLI prints that ``_AUTH_PATTERNS`` (billing/API-key
#: wording) does not cover — the gmk 401 read "Failed to authenticate. API
#: Error: 401 OAuth access token has expired".
_CLI_AUTH_PHRASES = ("failed to authenticate", "oauth access token", "not logged in")


class ClaudeCliAuthError(RuntimeError):
    """The CLI rejected its credential (HTTP 401/403, or the CLI's own auth /
    billing wording). Unlike a rate limit or an overload this will not heal on
    retry, so callers that fall back silently on ``RuntimeError`` should treat
    it as an operator-visible failure."""


#: A bare HTTP auth status in the CLI's own error text ("API Error: 403
#: Forbidden"), which would otherwise rank as the overload pattern "api error".
_CLI_AUTH_STATUS_RE = re.compile(r"\bapi error:?\s*40[13]\b")


def _is_auth_failure(stdout: str, stderr: str) -> bool:
    """True when a FAILED run's CLI-authored text says the credential was
    rejected. Only CLI text is read: stderr, an ``is_error`` envelope's
    ``result``, or stdout that is not a JSON envelope at all. A non-error
    envelope's ``result`` is the model's own prose and is never scanned."""
    try:
        envelope = json.loads(stdout.strip()) if stdout.strip() else None
    except (json.JSONDecodeError, ValueError):
        envelope = None
    if isinstance(envelope, dict):
        if envelope.get("api_error_status") in (401, 403, "401", "403"):
            return True
        cli_out = str(envelope.get("result") or "") if envelope.get("is_error") else ""
    else:
        cli_out = stdout
    text = f"{cli_out} {stderr}".lower()
    return (
        _matches(text, _AUTH_PATTERNS)
        or any(p in text for p in _CLI_AUTH_PHRASES)
        or _CLI_AUTH_STATUS_RE.search(text) is not None
    )


@dataclass
class ThrottlePolicy:
    """Opt-in retry orchestration for CLI calls (#1895 T2c).

    Canary run 2's lesson: without this, a rate-limited CLI call just burns
    the per-call timeout and surfaces as an opaque error — 639 of 640
    experiment slots starved that way. With a policy, each attempt is
    classified by the shared ``claude_classify`` rules: ``rate_limit``
    sleeps until the CLI's own printed reset (capped), ``overloaded`` takes
    the backoff ladder, ``hard_error`` surfaces immediately, and only
    exhausted retries raise. Constructor argument, deliberately not an env
    flag — the caller that wants hours-long sleeps must say so in code.

    All side-effect functions are injectable so the loop is unit-testable
    with no real sleeping.
    """

    max_attempts: int = 5
    # One wait never exceeds 6h: big enough to cover a 5-hour subscription
    # window in ONE sleep (waking early burns an attempt against the same
    # closed window), small enough that a reset-parse bug or a week-long
    # printed reset cannot hang the run.
    reset_sleep_cap_s: float = 21600.0
    sleep_fn: Callable[[float], None] = time.sleep
    # LOCAL NAIVE time, deliberately: the CLI prints reset clauses as local
    # wall-clock ("resets at 3pm"), and parse_reset_seconds does wall-clock
    # arithmetic in whatever frame `now` is in. A UTC clock misreads "3pm"
    # by the UTC offset — on an EDT host it became 11am-local, already past,
    # +1 day, capped sleep (panel round 2).
    now_fn: Callable[[], datetime] = field(default=datetime.now)
    jitter_fn: Callable[[], float] = field(default=lambda: random.uniform(0, 30))  # noqa: S311

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("ThrottlePolicy.max_attempts must be >= 1")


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

    def __init__(
        self,
        api_key: str | None = None,
        *,
        throttle_policy: ThrottlePolicy | None = None,
        strict_budget: bool = False,
        bare: bool = False,
        cwd: str | None = None,
        **_kwargs: Any,
    ) -> None:
        self._binary = os.environ.get("SIBYL_CLAUDE_CLI_BIN", "claude")
        self._timeout = float(os.environ.get("SIBYL_CLAUDE_CLI_TIMEOUT", "120"))
        self._throttle_policy = throttle_policy
        # bare: a TRUE model query — no tools, no settings/CLAUDE.md/user
        # memory, no MCP servers. Without it, `claude --print` from a project
        # directory is an AGENTIC session: it loads the repo's context and
        # can wander multiple tool-using turns (RSI canary run 3 attempt 1:
        # num_turns=4, 46s, a refusal to answer — read as mute timeouts at
        # the 120s ceiling). cwd: where the subprocess runs — callers that
        # must not inherit the parent's project directory pass a neutral one.
        self._bare = bare
        self._cwd = cwd
        # strict_budget: a reply that consumed the full max_tokens budget
        # RAISES (truncated = harness budget fault). OPT-IN because ~20 prose
        # callers (digests, analysts) legitimately write to their cap and
        # want the clipped text; structured-output callers (the RSI canary)
        # must never parse a cut-off artifact as model output.
        self._strict_budget = strict_budget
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
        cmd = [
            self._binary,
            "--print",
            "--output-format",
            "json",
        ]
        if self._bare:
            # The FULL isolation recipe, each piece verified live on the
            # deploy host (probe: result NONE, num_turns 1): tools off,
            # setting sources off, an explicitly EMPTY mcp-config (strict
            # alone only RESTRICTS to --mcp-config servers), and no
            # plan-mode system framing. Auto-memory is disabled via env
            # below — the panel-confirmed leak that rode straight through
            # --setting-sources "".
            cmd.extend(
                [
                    "--tools",
                    "",
                    "--setting-sources",
                    "",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                ]
            )
        else:
            # --permission-mode plan keeps the CLI from writing to the
            # filesystem during agentic automated runs (advisory only; the
            # agent can still produce text output).
            cmd.extend(["--permission-mode", "plan"])
        # Pass caller's requested model through. The CLI honors this even
        # under a Max subscription; Haiku invocations are ~2-5× cheaper
        # on quota than Opus, which matters when the analyst digest fires
        # daily on a cron.
        if model:
            cmd.extend(["--model", model])
        # Scrub environment so a compromised prompt can't exfiltrate
        # secrets (ALPACA_*, KALSHI_*, etc.). PATH + HOME locate the CLI's
        # config + binaries; the CLI's own subscription credential is the one
        # secret it needs (the process authenticates with it either way —
        # before 2026-09-13 it read the same class of credential from
        # ~/.claude). ANTHROPIC_API_KEY & co. stay OUT: they would bill the
        # per-call API instead of the subscription.
        safe_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", ""),
            "TERM": "dumb",
        }
        credential = os.environ.get(_CLI_CREDENTIAL_ENV)
        if credential:
            safe_env[_CLI_CREDENTIAL_ENV] = credential
        # USER: the macOS keychain login is keyed on it (`claude auth status`
        # under env -i PATH HOME TERM: loggedIn=false; + USER: true).
        user = os.environ.get("USER")
        if user:
            safe_env["USER"] = user
        if self._bare:
            # Auto-memory loads INDEPENDENTLY of --setting-sources (panel
            # HIGH, confirmed live: the user's MEMORY.md — on the deploy
            # host, the trading system's own memory — leaked into a
            # market-blind instrument). The fresh empty cwd already denies
            # it a project identity; this is the belt to that suspender.
            safe_env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"

        policy = self._throttle_policy
        attempts = policy.max_attempts if policy else 1
        last_detail = ""
        for attempt in range(attempts):
            rc, out, err, timed_out = self._run_once(cmd, prompt, safe_env)

            if timed_out:
                # Classify the PARTIAL output captured by the kill path —
                # canary run 2's calls died at the ceiling with their
                # rate-limit message unread. A rate-limit-shaped partial is
                # a rate limit; an auth-shaped one surfaces; a mute timeout
                # is a retryable transient.
                kind, detail = classify_outcome(124, out, err)
                if kind == "hard_error" and not _matches((out + " " + err).lower(), _AUTH_PATTERNS):
                    kind, detail = "overloaded", f"timed out after {self._timeout}s"
                if policy is None:
                    raise RuntimeError(f"claude CLI timed out after {self._timeout}s")
            else:
                kind, detail = classify_outcome(rc, out, err)

            if kind == "ok" or (kind == "no_output" and self._strict_budget):
                # Strict clients route an empty-result envelope through the
                # envelope contract too, so the raise carries the PRECISE
                # diagnosis (an empty max_tokens cut says "truncated", not
                # "no usable reply") — attempt-3 forensics ride the message.
                return self._parse_response(out, model=model, max_tokens=max_tokens)
            # An auth failure is typed (still a RuntimeError, same message) so
            # callers can surface it instead of silently falling back. It
            # outranks the transient wording the same text can carry — a bare
            # stderr "Failed to authenticate. API Error: 401" matches the
            # overload pattern "api error" — so it is never retried.
            auth_failure = _is_auth_failure(out, err)
            if auth_failure:
                kind = "hard_error"
            exc_type = ClaudeCliAuthError if auth_failure else RuntimeError
            if policy is None:
                if rc != 0:
                    raise exc_type(f"claude CLI exited {rc}: {(err or out or '')[:500]}")
                raise exc_type(f"claude CLI returned no usable reply: {detail}")
            if kind == "hard_error":
                raise exc_type(f"claude CLI hard error: {detail}")

            last_detail = detail or kind
            if attempt + 1 >= attempts:
                break
            if kind == "rate_limit":
                reset = parse_reset_seconds(f"{out} {err}", policy.now_fn())
                sleep_s = compute_sleep(
                    "rate_limit", attempt, reset_seconds=reset, jitter=policy.jitter_fn()
                )
            else:  # overloaded / no_output — the transient ladder
                sleep_s = compute_sleep(
                    "overloaded", attempt, reset_seconds=None, jitter=policy.jitter_fn()
                )
            sleep_s = min(sleep_s, policy.reset_sleep_cap_s)
            logger.warning(
                "claude CLI %s (attempt %d/%d): sleeping %.0fs — %s",
                kind,
                attempt + 1,
                attempts,
                sleep_s,
                detail[:120],
            )
            policy.sleep_fn(sleep_s)

        raise RuntimeError(f"claude CLI retries exhausted after {attempts} attempts: {last_detail}")

    def _run_once(
        self, cmd: list[str], prompt: str, safe_env: dict[str, str]
    ) -> tuple[int, str, str, bool]:
        """One subprocess invocation → ``(returncode, stdout, stderr,
        timed_out)``. On timeout the whole process group is SIGKILLed and the
        PARTIAL output from the reap is returned rather than discarded — the
        classifier needs it (a throttled CLI may print its rate-limit message
        and then block)."""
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
                cwd=self._cwd,
                start_new_session=True,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"claude CLI binary not found at {self._binary!r}; "
                "set SIBYL_CLAUDE_CLI_BIN or install the claude CLI"
            ) from exc
        try:
            out, err = proc.communicate(input=prompt, timeout=self._timeout)
            return proc.returncode or 0, out or "", err or "", False
        except subprocess.TimeoutExpired:
            # SIGKILL the whole group, then reap so the pipe closes and we
            # don't leak a zombie (communicate returns promptly once dead).
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass
            partial_out, partial_err = "", ""
            try:
                partial_out, partial_err = proc.communicate(timeout=5)
            except (subprocess.TimeoutExpired, ValueError, OSError):
                pass
            return 124, partial_out or "", partial_err or "", True

    def _parse_response(self, stdout: str, *, model: str, max_tokens: int) -> _CliResponse:
        """Envelope → response, with the mechanical instrument-edge rules
        (#1895, amendment §4.3): what the transport can prove broken RAISES —
        an empty reply and a ``max_tokens``-truncated reply are transport/
        budget faults, never content for the caller to misparse."""
        stdout = (stdout or "").strip()
        text = stdout
        usage = _CliUsage()
        num_turns: int | None = None
        stop_reason: str | None = None
        envelope_parsed = False
        try:
            data = json.loads(stdout)
            # Claude Code JSON envelope: {"type": "result", "result": "...",
            # "usage": {"input_tokens": N, "output_tokens": N}, ...}
            if isinstance(data, dict) and "result" in data:
                envelope_parsed = True
                text = str(data.get("result", ""))
                usage_data = data.get("usage") or {}
                usage = _CliUsage(
                    input_tokens=int(usage_data.get("input_tokens", 0)),
                    output_tokens=int(usage_data.get("output_tokens", 0)),
                )
                raw_turns = data.get("num_turns")
                if isinstance(raw_turns, int) and not isinstance(raw_turns, bool):
                    num_turns = raw_turns
                raw_stop = data.get("stop_reason")
                if isinstance(raw_stop, str):
                    stop_reason = raw_stop
        except (json.JSONDecodeError, ValueError):
            # CLI returned raw text — treat the whole stdout as the result.
            # This happens on older claude versions without --output-format.
            logger.debug("claude CLI returned non-JSON stdout; using raw text")

        if self._bare and num_turns is not None and num_turns != 1:
            # Single-turn is a MEASURED invariant, not an assumption (panel,
            # 5 legs): the wandering mechanism burned two canary runs while
            # presenting as mute timeouts. A multi-turn bare reply means the
            # isolation failed — an instrument fault, never model output.
            raise RuntimeError(
                f"bare call reported num_turns={num_turns} (expected 1) — "
                "the no-tools isolation did not hold; instrument fault"
            )

        # STRICT clients (structured-output callers — the RSI canary) get a
        # FAIL-CLOSED envelope contract. Attempt 2 burned 15/18 slots on token
        # arithmetic (the CLI never enforces the SDK-shape max_tokens); the
        # panel's round-2 point: the replacement must not simply ASSUME the
        # next envelope field. Truncation = the envelope's OWN stop statement
        # (max_tokens / context-window); a complete `end_turn` or `refusal`
        # flows onward to the parser (verbose or refusing non-JSON becomes
        # INVALID_ARTIFACT — the legitimate model-side observation); anything
        # else — raw text, a missing or unrecognized stop_reason — is an
        # unverified terminal state and raises rather than classifying.
        if self._strict_budget:
            if not envelope_parsed:
                raise RuntimeError(
                    "claude CLI returned no parseable JSON envelope under strict "
                    "mode — a structured-output caller cannot classify raw text"
                )
            if stop_reason in _TRUNCATION_STOP_REASONS:
                raise RuntimeError(
                    f"claude CLI reply truncated (stop_reason={stop_reason}, "
                    f"output_tokens={usage.output_tokens}) — a harness budget "
                    "fault, not model output"
                )
            if stop_reason not in _STRICT_ACCEPT_STOP_REASONS:
                raise RuntimeError(
                    f"claude CLI stop_reason={stop_reason!r} is missing or "
                    "unrecognized under strict mode — failing closed rather than "
                    "classifying an unverified terminal state as model output"
                )

        if not text.strip():
            raise RuntimeError("claude CLI returned an empty reply on a clean exit")

        return _CliResponse(
            content=[_CliTextBlock(text=text)],
            usage=usage,
            model=model,
            stop_reason=stop_reason or "end_turn",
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

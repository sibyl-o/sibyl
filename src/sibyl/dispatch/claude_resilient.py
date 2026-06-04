"""Rate-limit-aware wrapper around headless ``claude -p``.

The autonomous dev loop (``scripts/auto_dev_supervisor.sh`` →
:mod:`sibyl.dispatch.worker`) drives ``claude`` unattended. The single
biggest failure mode in practice is a Max-plan **usage limit** or a
transient **overloaded** error mid-task: the bare ``subprocess.run`` in
the original worker treated *any* non-zero exit as a hard failure and
burned a retry immediately, so a rate-limit "crashed" the task instead
of waiting it out.

This module replaces that with a runner that:

1. Invokes ``claude -p`` with ``--output-format json`` (parsed envelope)
   and ``--dangerously-skip-permissions`` (unattended; the worktree +
   the PreToolUse git-guard are the safety envelope).
2. **Classifies** the outcome from the JSON envelope *and* the raw
   stderr/stdout (text-regex fallback): ``ok`` / ``rate_limit`` /
   ``overloaded`` / ``hard_error`` / ``no_output``.
3. On ``rate_limit`` it parses any ``resets at <time>`` clause and
   **sleeps until the reset** (else exponential backoff); on
   ``overloaded`` it uses a shorter backoff. A ``hard_error`` is
   surfaced immediately (retrying a bad prompt won't help).
4. Bounds total wall-clock (``SIBYL_AUTODEV_MAX_WAIT_S``, default 8h) so
   it can never hang a worker forever.

Auth note: like :mod:`sibyl.learning.claude_print_invoker`, the
subprocess env strips ``ANTHROPIC_API_KEY`` & friends so the call bills
the operator's Max-plan subscription, not the paid API. There is
deliberately **no Ollama fallback** here — Ollama can't be trusted to
edit this codebase, so on a rate-limit we *wait* rather than degrade.

Everything is dependency-injected (``runner`` / ``sleep_fn`` / ``now_fn``
/ ``jitter_fn``) so the retry/backoff/reset-parse logic is unit-testable
with no real subprocesses and no real sleeping.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sibyl.learning.claude_print_invoker import claude_subprocess_env, resolve_claude_bin

logger = logging.getLogger(__name__)

# ── tunables (env-overridable) ────────────────────────────────────────
_DEFAULT_MAX_WAIT_S = int(os.environ.get("SIBYL_AUTODEV_MAX_WAIT_S", str(8 * 3600)))
_DEFAULT_TURN_TIMEOUT_S = int(os.environ.get("SIBYL_AUTODEV_TURN_TIMEOUT_S", "1800"))

# Backoff ladders (seconds), indexed by prior-attempt count, last value
# repeats as the cap.
_RATE_BACKOFF = (300, 600, 1200, 3600)
_OVERLOAD_BACKOFF = (30, 120, 300)
_MAX_JITTER_S = 60

# Classification patterns (checked against the lowercased combined text).
# Rate-limit is checked *before* overloaded so "usage limit" wins over a
# co-occurring "overloaded".
_RATE_PATTERNS = (
    "usage limit",
    "rate limit",
    "rate_limit",
    "ratelimit",
    "429",
    "claude usage limit reached",
    "approaching your usage limit",
    "5-hour limit",
    "weekly limit",
    "limit will reset",
    "resets at",
    "reset at",
)
_OVERLOAD_PATTERNS = (
    "overloaded",
    "overloaded_error",
    "529",
    "503",
    "502",
    "500 ",
    "internal server error",
    "service unavailable",
    "api error",
    "bad gateway",
    "connection reset",
    "connection error",
    "econnreset",
    "etimedout",
    "timed out",
    "timeout",
)
# Auth / billing / config errors — surfacing, never retrying (waiting
# won't fix a missing credential or an exhausted credit balance). NB:
# in the worker these shouldn't occur — the subprocess env strips
# ANTHROPIC_API_KEY so calls bill the Max plan — but if the scrub is ever
# bypassed, "Credit balance is too low" must NOT look like success.
_AUTH_PATTERNS = (
    "credit balance",
    "authentication_error",
    "invalid api key",
    "invalid x-api-key",
    "unauthorized",
)


@dataclass
class ClaudeResult:
    """Outcome of :func:`run_claude_resilient`."""

    status: str  # ok | rate_limited_gaveup | hard_error | no_output
    text: str
    returncode: int | None
    waited_s: float
    attempts: int
    detail: str


# ── pure helpers (unit-tested directly) ───────────────────────────────


def _extract_result_text(stdout: str) -> tuple[str, str]:
    """Return ``(result_text, subtype)`` parsed from a ``--output-format
    json`` envelope, falling back to the raw stdout when it isn't JSON.

    Claude's headless JSON envelope looks like::

        {"type": "result", "subtype": "success", "is_error": false,
         "result": "<final text>", ...}

    On error the ``subtype`` carries the machine reason and ``result``
    often carries the human message (incl. any usage-limit text).
    """
    stripped = stdout.strip()
    if not stripped:
        return "", ""
    try:
        env = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return stdout, ""
    if not isinstance(env, dict):
        return stdout, ""
    result = env.get("result")
    subtype = env.get("subtype") or ""
    text = result if isinstance(result, str) else json.dumps(env)
    return text, str(subtype)


def classify_outcome(returncode: int, stdout: str, stderr: str) -> tuple[str, str]:
    """Classify a claude invocation. Returns ``(kind, detail)`` where
    ``kind`` ∈ {``ok``, ``no_output``, ``rate_limit``, ``overloaded``,
    ``hard_error``}.

    Pure: no I/O. Uses both the structured JSON envelope (``is_error`` /
    ``api_error_status``) *and* a text haystack (result + subtype + raw
    stdout/stderr) so failures are caught whether claude reported them
    in-band (JSON) or out-of-band (stderr). A clean exit whose envelope
    carries ``is_error: true`` (e.g. a 400 "Credit balance is too low")
    must NOT be mistaken for success.
    """
    env = _parse_envelope(stdout)
    result_text, subtype = _extract_result_text(stdout)
    is_error = bool(env.get("is_error")) if env else False
    raw_status = env.get("api_error_status") if env else None
    api_status = (
        raw_status if isinstance(raw_status, int) and not isinstance(raw_status, bool) else None
    )

    # A clean exit with a non-error envelope IS success. Crucially, do NOT
    # scan the agent's own result prose for rate/overload keywords in this
    # case: a successful turn legitimately *describes* things like "timeout"
    # or "connection" handling (e.g. documenting a retry loop), which would
    # otherwise false-trip the classifier into a needless backoff/retry.
    # Only treat the text patterns as signal when there's a real error.
    errored = returncode != 0 or is_error or api_status is not None
    if not errored:
        if not result_text.strip():
            return "no_output", "claude exited 0 with empty result"
        return "ok", ""

    haystack = " ".join((result_text, subtype, stdout, stderr)).lower()
    detail = _detail(result_text or stderr or stdout)
    # 1. Auth / billing / config — surface, don't retry.
    if api_status in (401, 403) or _matches(haystack, _AUTH_PATTERNS):
        return "hard_error", detail or "auth/credit/config error"
    # 2. Rate / usage limit (incl. HTTP 429). Checked before overloaded
    #    so "usage limit" wins over a co-occurring "overloaded".
    if api_status == 429 or _matches(haystack, _RATE_PATTERNS):
        return "rate_limit", detail
    # 3. Transient / overloaded (incl. any 5xx).
    if (api_status is not None and api_status >= 500) or _matches(haystack, _OVERLOAD_PATTERNS):
        return "overloaded", detail
    # 4. Errored but unclassified → hard error.
    return "hard_error", detail or f"exit {returncode}"


def _parse_envelope(stdout: str) -> dict | None:
    """Parse a ``--output-format json`` envelope; ``None`` if not JSON."""
    stripped = stdout.strip()
    if not stripped:
        return None
    try:
        env = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return None
    return env if isinstance(env, dict) else None


def _matches(haystack: str, patterns: tuple[str, ...]) -> bool:
    return any(p in haystack for p in patterns)


def _detail(text: str) -> str:
    return (text or "").strip().replace("\n", " ")[:200]


_TIME_RE = re.compile(
    r"reset[^.]*?\bat\b\s*(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?",
    re.IGNORECASE,
)
_IN_RE = re.compile(
    r"reset[^.]*?\bin\b\s*(?:(\d+)\s*hours?)?\s*(?:(\d+)\s*min(?:ute)?s?)?",
    re.IGNORECASE,
)


def parse_reset_seconds(text: str, now: datetime) -> float | None:
    """Best-effort parse of a ``resets at <time>`` / ``resets in N`` clause
    into seconds-from-``now`` to sleep. Returns ``None`` when no usable
    reset hint is present (caller falls back to backoff).
    """
    # "resets in 2 hours 30 minutes" / "in 45 minutes"
    m = _IN_RE.search(text)
    if m and (m.group(1) or m.group(2)):
        hours = int(m.group(1) or 0)
        mins = int(m.group(2) or 0)
        secs = hours * 3600 + mins * 60
        return float(secs) if secs > 0 else None

    # "resets at 3pm" / "at 15:00" / "at 3:30 pm"
    m = _TIME_RE.search(text)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").replace(".", "").lower()
    if ampm == "pm" and hour != 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)  # next occurrence of that wall-clock time
    return (target - now).total_seconds()


def compute_sleep(
    kind: str,
    attempt: int,
    *,
    reset_seconds: float | None,
    jitter: float,
) -> float:
    """Seconds to sleep before the next attempt. Pure."""
    ladder: tuple[int, ...]
    if kind == "rate_limit":
        if reset_seconds is not None and reset_seconds > 0:
            return reset_seconds + jitter
        ladder = _RATE_BACKOFF
    elif kind == "overloaded":
        ladder = _OVERLOAD_BACKOFF
    else:
        return 0.0
    idx = min(attempt, len(ladder) - 1)
    return float(ladder[idx]) + jitter


_DEFAULT_AUTODEV_EFFORT = "max"


def resolve_effort() -> str | None:
    """Reasoning-effort level for auto-dev turns, passed to ``claude --effort``.

    Defaults to ``max`` — the deepest reasoning tier, which the docs note has
    *no constraint on token spending*. That's acceptable here because the
    TODOS.md queue bounds how many tasks ever run, so the per-task spend is
    the operator's deliberate choice, not an unbounded loop.

    Override per host with ``SIBYL_AUTODEV_EFFORT``: set ``high``/``xhigh`` to
    dial back, or ``auto`` (also ``default``/``none``/empty) to fall back to
    the model + settings default and emit no ``--effort`` flag at all.
    """
    raw = os.environ.get("SIBYL_AUTODEV_EFFORT", _DEFAULT_AUTODEV_EFFORT).strip()
    if not raw or raw.lower() in {"auto", "default", "none"}:
        return None
    return raw


def build_cmd(
    brief: str,
    *,
    resume: bool,
    claude_bin: str,
    output_format: str = "json",
    effort: str | None = None,
) -> list[str]:
    """Construct the headless claude argv. ``resume`` continues the most
    recent conversation in ``cwd`` so iterate-to-green keeps context.

    ``effort`` (``low``/``medium``/``high``/``xhigh``/``max``) sets the
    reasoning-effort tier for the turn via ``--effort``; ``None`` omits the
    flag and leaves the model + settings default in place. Each headless
    ``claude -p`` call is its own one-shot session, so the level applies in
    full to that task (the "max is session-only" interactive caveat is moot).
    """
    cmd = [claude_bin]
    if resume:
        cmd.append("--continue")
    cmd += [
        "-p",
        brief,
        "--output-format",
        output_format,
        "--dangerously-skip-permissions",
    ]
    if effort:
        cmd += ["--effort", effort]
    return cmd


# ── orchestrator ──────────────────────────────────────────────────────

# A runner returns (returncode, stdout, stderr).
RunnerFn = Callable[[list[str], "os.PathLike[str] | str | None", int], "tuple[int, str, str]"]


def _default_runner(cmd: list[str], cwd, timeout_s: int) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=claude_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        # Treat as overloaded/transient — a hung turn is worth one retry.
        return 124, _as_text(exc.stdout), f"timeout after {timeout_s}s"
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _as_text(value: bytes | str | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value


def run_claude_resilient(
    brief: str,
    *,
    cwd: os.PathLike[str] | str | None = None,
    resume: bool = False,
    max_wait_s: int = _DEFAULT_MAX_WAIT_S,
    turn_timeout_s: int = _DEFAULT_TURN_TIMEOUT_S,
    runner: RunnerFn | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    jitter_fn: Callable[[], float] | None = None,
) -> ClaudeResult:
    """Run ``claude -p brief`` headless, waiting out rate-limits.

    Loops: invoke → classify → (sleep & retry on rate_limit/overloaded |
    return on ok/no_output/hard_error). Gives up with
    ``status="rate_limited_gaveup"`` once the *next* required wait would
    push cumulative sleep past ``max_wait_s``.
    """
    runner = runner or _default_runner
    sleep_fn = sleep_fn or _real_sleep
    now_fn = now_fn or (lambda: datetime.now(UTC))
    jitter_fn = jitter_fn or (lambda: random.uniform(0, _MAX_JITTER_S))  # noqa: S311

    claude_bin = resolve_claude_bin()
    cmd = build_cmd(brief, resume=resume, claude_bin=claude_bin, effort=resolve_effort())

    waited = 0.0
    attempt = 0
    while True:
        rc, stdout, stderr = runner(cmd, cwd, turn_timeout_s)
        kind, detail = classify_outcome(rc, stdout, stderr)
        logger.info("claude attempt=%d rc=%s kind=%s detail=%s", attempt, rc, kind, detail[:120])

        if kind == "ok":
            text, _ = _extract_result_text(stdout)
            return ClaudeResult("ok", text, rc, waited, attempt + 1, detail)
        if kind == "no_output":
            return ClaudeResult("no_output", "", rc, waited, attempt + 1, detail)
        if kind == "hard_error":
            return ClaudeResult("hard_error", "", rc, waited, attempt + 1, detail)

        # Transient: rate_limit | overloaded → compute the wait.
        reset_seconds = parse_reset_seconds(detail, now_fn()) if kind == "rate_limit" else None
        sleep_s = compute_sleep(kind, attempt, reset_seconds=reset_seconds, jitter=jitter_fn())
        if waited + sleep_s > max_wait_s:
            logger.warning(
                "claude rate-limited; next wait %.0fs over budget %ds (waited %.0fs); give up",
                sleep_s,
                max_wait_s,
                waited,
            )
            return ClaudeResult("rate_limited_gaveup", "", rc, waited, attempt + 1, detail)

        logger.warning(
            "claude %s — sleeping %.0fs then retrying (attempt %d)", kind, sleep_s, attempt
        )
        sleep_fn(sleep_s)
        waited += sleep_s
        attempt += 1


def _real_sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)

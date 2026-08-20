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

import logging
import os
import random
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

# Classification + backoff arithmetic moved VERBATIM to
# sibyl.claude_classify (shared with sibyl.claude_cli's ThrottlePolicy —
# one parser for the CLI's output dialect, two transports). Re-exported
# here so existing callers and tests keep their import surface.
from sibyl.claude_classify import (  # noqa: F401  (re-exports)
    _AUTH_PATTERNS,
    _IN_RE,
    _OVERLOAD_BACKOFF,
    _OVERLOAD_PATTERNS,
    _RATE_BACKOFF,
    _RATE_PATTERNS,
    _TIME_RE,
    _detail,
    _extract_result_text,
    _matches,
    _parse_envelope,
    classify_outcome,
    compute_sleep,
    parse_reset_seconds,
)
from sibyl.learning.claude_print_invoker import claude_subprocess_env, resolve_claude_bin

logger = logging.getLogger(__name__)

# ── tunables (env-overridable) ────────────────────────────────────────
_DEFAULT_MAX_WAIT_S = int(os.environ.get("SIBYL_AUTODEV_MAX_WAIT_S", str(8 * 3600)))
_DEFAULT_TURN_TIMEOUT_S = int(os.environ.get("SIBYL_AUTODEV_TURN_TIMEOUT_S", "1800"))
_MAX_JITTER_S = 60  # orchestrator-local; the pure ladders live in claude_classify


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

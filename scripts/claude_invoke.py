#!/usr/bin/env python3
"""Drop-in replacement for ``claude --print`` with Ollama fallback + circuit breaker.

Background
----------
Five claude-routines on gmk still call ``claude --print`` inline:

  - 01-morning-health.sh
  - 05-weekly-meta-review.sh
  - 07-research-audit.sh
  - 08-research-hypothesis.sh
  - 09-research-tournament.sh

Each currently hard-fails when claude is unreachable (expired session,
network blip, billing issue). The routines exit non-zero, the ticket
stays in the queue, no lesson is recorded, no Ollama fallback fires.
This script is a one-line drop-in replacement that closes that gap.

Behavior
--------
- Reads the prompt from stdin (or from --prompt-file).
- Tries claude --print first (via shared
  :mod:`sibyl.learning.claude_print_invoker`), strips
  ANTHROPIC_API_KEY env so the Max-plan subscription is used.
- Falls back to Ollama if claude fails, unless ``--no-fallback`` is set
  (auto-fix paths that need claude's code-edit semantics).
- Records provider outcome to ``data/llm_provider_stats.json``.
- Implements a **24-hour circuit breaker**: if claude has failed
  ``_CIRCUIT_BREAKER_THRESHOLD`` times in the last day, skip the
  claude attempt entirely and go straight to Ollama. Lets gmk keep
  running even when Anthropic is degraded — the routines record
  reduced-quality outputs rather than no outputs.

Exit codes
----------
  0 — success (stdout has the response, stderr tags with `provider=...`)
  1 — circuit breaker open AND fallback disabled, or stdin empty
  2 — both providers failed
  3 — argument parse error

Usage
-----
::

    # In a shell routine, replace:
    #   claude --print "$PROMPT" > output.txt
    # With:
    #   uv run python scripts/claude_invoke.py <<< "$PROMPT" > output.txt

    # Suppress Ollama fallback (for code-edit invocations):
    uv run python scripts/claude_invoke.py --no-fallback <<< "$PROMPT"

    # Inspect circuit-breaker state without invoking:
    uv run python scripts/claude_invoke.py --circuit-state
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

logger = logging.getLogger("claude_invoke")

# Open the breaker after N consecutive claude failures in the lookback
# window. Tuned for the gmk routine cadence: 5/day plus the chatops
# minute timer means ~150 invocations/day in steady state, so a
# threshold of 5 within 24h is "claude has been broken for hours, not
# a transient blip". The window resets on first claude success.
_CIRCUIT_BREAKER_THRESHOLD: Final[int] = 5
_CIRCUIT_BREAKER_WINDOW: Final[timedelta] = timedelta(hours=24)
_PROVIDER_STATS_PATH: Final[Path] = Path("data/llm_provider_stats.json")


def _circuit_breaker_open() -> tuple[bool, str]:
    """Return ``(open, reason)`` based on the recent provider stats.

    The breaker is "open" iff claude has failed ``threshold`` or more
    times in the lookback window without a subsequent claude success.
    Returns a human-readable ``reason`` either way so the caller can
    log + emit a structured outcome.
    """
    if not _PROVIDER_STATS_PATH.is_file():
        return False, "no prior provider stats — first invocation"
    try:
        stats = json.loads(_PROVIDER_STATS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return False, "provider stats unreadable; assuming closed"

    history = stats.get("history") or []
    if not history:
        return False, "no provider call history yet"

    cutoff = (datetime.now(UTC) - _CIRCUIT_BREAKER_WINDOW).isoformat()
    consecutive_fails = 0
    for entry in reversed(history):
        if entry.get("provider") != "claude":
            continue
        # Once we see a successful claude call, the streak is broken.
        if entry.get("ok"):
            break
        if entry.get("ts", "") < cutoff:
            break
        consecutive_fails += 1
        if consecutive_fails >= _CIRCUIT_BREAKER_THRESHOLD:
            return (
                True,
                f"{consecutive_fails} consecutive claude failures in last 24h (threshold reached)",
            )
    return False, f"{consecutive_fails} consecutive claude failures (under threshold)"


def _append_history(provider: str, ok: bool) -> None:
    """Append an entry to data/llm_provider_stats.json::history.

    Best-effort. We don't want to fail a routine because the audit
    file can't be written.
    """
    try:
        _PROVIDER_STATS_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _PROVIDER_STATS_PATH.is_file():
            stats = json.loads(_PROVIDER_STATS_PATH.read_text())
        else:
            stats = {}
        history = stats.setdefault("history", [])
        history.append(
            {
                "provider": provider,
                "ok": ok,
                "ts": datetime.now(UTC).isoformat(),
            }
        )
        # Cap history at 500 entries — well over the 24h window for any
        # plausible cadence, but stops the file from growing unbounded.
        if len(history) > 500:
            del history[: len(history) - 500]
        _PROVIDER_STATS_PATH.write_text(json.dumps(stats, indent=2))
    except OSError:
        logger.debug("could not append provider history", exc_info=True)


def _read_prompt(args: argparse.Namespace) -> str | None:
    if args.prompt_file:
        try:
            return Path(args.prompt_file).read_text()
        except OSError as exc:
            logger.error("prompt-file %s unreadable: %s", args.prompt_file, exc)
            return None
    if sys.stdin.isatty():
        logger.error("no prompt — pipe via stdin or pass --prompt-file PATH")
        return None
    return sys.stdin.read()


def _emit_circuit_state() -> int:
    """``--circuit-state`` handler: print JSON state, exit 0."""
    open_, reason = _circuit_breaker_open()
    print(
        json.dumps(
            {
                "open": open_,
                "reason": reason,
                "threshold": _CIRCUIT_BREAKER_THRESHOLD,
                "window_hours": int(_CIRCUIT_BREAKER_WINDOW.total_seconds() // 3600),
            }
        )
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--no-fallback",
        action="store_true",
        help="Disable Ollama fallback (use for code-edit invocations).",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="Per-provider subprocess timeout in seconds (default: 600).",
    )
    p.add_argument(
        "--prompt-file",
        help="Read prompt from FILE instead of stdin.",
    )
    p.add_argument(
        "--circuit-state",
        action="store_true",
        help="Print the circuit-breaker state as JSON and exit (no LLM call).",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stderr,
    )
    args = _build_parser().parse_args(argv)

    if args.circuit_state:
        return _emit_circuit_state()

    prompt = _read_prompt(args)
    if not prompt:
        return 3

    # Lazy import — keeps --help fast.
    from sibyl.learning.claude_print_invoker import call_claude, call_ollama

    # ── Circuit breaker check ──────────────────────────────────────
    open_, reason = _circuit_breaker_open()
    if open_:
        logger.warning("circuit breaker open: %s", reason)
        if args.no_fallback:
            # Code-edit path; no point in Ollama (it can't edit files).
            print("provider=none reason=circuit_open_no_fallback", file=sys.stderr)
            return 1
        # Skip the claude attempt; go straight to Ollama.
        out = call_ollama(prompt, timeout_s=args.timeout)
        _append_history("ollama", ok=out is not None)
        if out is None:
            print("provider=none reason=circuit_open_ollama_failed", file=sys.stderr)
            return 2
        sys.stdout.write(out)
        print("provider=ollama reason=circuit_open", file=sys.stderr)
        return 0

    # ── Normal path ────────────────────────────────────────────────
    out = call_claude(prompt, timeout_s=args.timeout)
    if out is not None:
        _append_history("claude", ok=True)
        sys.stdout.write(out)
        print("provider=claude", file=sys.stderr)
        return 0
    _append_history("claude", ok=False)

    if args.no_fallback:
        print("provider=none reason=claude_failed_no_fallback", file=sys.stderr)
        return 2

    # Fall back to Ollama
    out = call_ollama(prompt, timeout_s=args.timeout)
    _append_history("ollama", ok=out is not None)
    if out is None:
        print("provider=none reason=both_providers_failed", file=sys.stderr)
        return 2
    sys.stdout.write(out)
    print("provider=ollama reason=claude_failed", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Shared invocation layer for ``claude --print`` and Ollama fallback.

Background
----------
Sibyl's claude-routines (and any ad-hoc script that wants to call an
LLM from cron) need three things consistently:

1. **Locate the claude binary** robustly under systemd PATH quirks.
2. **Strip ANTHROPIC_API_KEY from the subprocess env** so claude routes
   the call through the operator's Max-plan session
   (~/.claude/.credentials.json) rather than charging the paid API key.
   This regression bit us once already — see ``project_flywheel_stabilization``
   memory for the post-mortem.
3. **Fall back to local Ollama** when claude is unreachable so a single
   provider outage doesn't break the flywheel.

These three concerns originally lived inline in
``scripts/weekly_lessons_synthesis.py`` (commit f8a53769 area). Lifted
here on 2026-05-10 so the cross-domain digest routine + future claude-
driven routines reuse the exact same invocation contract — keeping the
auth + fallback policy in one place so it can't drift across callers.

Public surface
--------------
- :func:`call_llm` — try claude, fall back to ollama, return (text, provider)
- :func:`call_claude` — claude --print only (returns None on any failure)
- :func:`call_ollama` — local ollama only (returns None on any failure)
- :func:`record_provider_use` — append outcome to the dashboard counter

All four functions are safe to call from cron; they log structured
warnings on failure and never raise.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

_PROVIDER_COUNTER_PATH = Path("data/llm_provider_stats.json")
_PINNED_CLAUDE_BIN = "/home/sibyl/.local/bin/claude"
_DEFAULT_TIMEOUT_S = 600
_DEFAULT_OLLAMA_MODEL = "qwen2.5:7b"
_DEFAULT_OLLAMA_URL = "http://localhost:11434"

# Context window sent as ``num_ctx`` on every ``/api/generate`` call.
OLLAMA_NUM_CTX = 16384
# Tokens kept free for the model's reply when checking a prompt against num_ctx.
OLLAMA_OUTPUT_RESERVE_TOKENS = 2048
# Average characters per token used for the kill-switch investigator's
# whole-prompt ceiling (a budget heuristic, NOT a bound). Measured on gmk,
# 2026-10-17 trip 4099: a 1,274,388-char prompt (indent-2 JSON packet) was
# counted by Ollama's qwen2.5 tokenizer as 696,477 tokens (``truncating input
# prompt limit=16384 prompt=696477``), i.e. 1.83 chars/token averaged over the
# packet. Dense content runs lower: on the same packet's sections the
# qwen2.5-7B tokenizer measured pnl_history indent-2 JSON at 1.45, compact
# JSON at 1.34 and a digit run at 1.00 chars/token. The Ollama guard therefore
# does not use this ratio; it counts UTF-8 bytes (:func:`max_prompt_tokens`).
CHARS_PER_TOKEN_FLOOR = 1.5
# Provider label ``call_llm`` returns when claude failed and the Ollama context
# guard refused the prompt without calling Ollama.
OLLAMA_REFUSED_PROVIDER = "ollama_refused"


def estimate_prompt_tokens(prompt: str) -> int:
    """Average-ratio estimate of ``prompt``'s token count (chars / CHARS_PER_TOKEN_FLOOR).

    Not an upper bound: digit-dense or compact-JSON text tokenizes denser.
    """
    return math.ceil(len(prompt) / CHARS_PER_TOKEN_FLOOR)


def max_prompt_tokens(prompt: str) -> int:
    """Strict upper bound on a byte-level BPE token count: ``prompt``'s UTF-8 bytes.

    Every byte-level BPE token (qwen2.5's tokenizer is one) covers at least one
    byte, so the content can never tokenize to more tokens than it has bytes.
    The chat template Ollama wraps around it is not counted; the reply reserve
    absorbs it.
    """
    return len(prompt.encode("utf-8"))


def ollama_context_overflow(prompt: str, *, num_ctx: int = OLLAMA_NUM_CTX) -> str | None:
    """Return a named reason when ``prompt`` would not fit Ollama's context, else None.

    Ollama does not reject an oversized prompt: it keeps the first few tokens
    plus the last ``num_ctx`` and answers that fragment (a server-side log
    line is the only trace). A caller that cannot accept a truncated prompt
    checks here first.
    """
    bound = max_prompt_tokens(prompt)
    limit = num_ctx - OLLAMA_OUTPUT_RESERVE_TOKENS
    if bound > limit:
        return (
            f"prompt_exceeds_context: max_tokens={bound} > limit={limit} "
            f"(num_ctx={num_ctx}, bytes={bound}, chars={len(prompt)})"
        )
    return None


def resolve_claude_bin() -> str:
    """Locate the ``claude`` binary — defense-in-depth against systemd PATH quirks.

    Lookup order:
    1. ``SIBYL_CLAUDE_CLI_BIN`` env override.
    2. ``/home/sibyl/.local/bin/claude`` — the pinned install on gmk.
    3. ``shutil.which("claude")`` — fallback for dev machines.
    4. Bare ``"claude"`` — last-resort, surfaces FileNotFoundError to caller.
    """
    override = os.environ.get("SIBYL_CLAUDE_CLI_BIN")
    if override and Path(override).is_file():
        return override
    if Path(_PINNED_CLAUDE_BIN).is_file():
        return _PINNED_CLAUDE_BIN
    found = shutil.which("claude")
    if found:
        return found
    return "claude"


def claude_subprocess_env() -> dict[str, str]:
    """Build the env for the claude subprocess.

    CRITICAL: strip ``ANTHROPIC_API_KEY`` (and friends) from the inherited
    env. Claude Code's authentication priority is:

        ANTHROPIC_API_KEY env > .credentials.json (subscription session)

    If ``/etc/sibyl/env`` exports ``ANTHROPIC_API_KEY`` (it does, for other
    consumers like ``LLMSignalCache``), Claude Code routes invocations
    through the API instead of the operator's Max plan subscription. The
    result is "Credit balance is too low" errors even though the
    subscription is paid + active.

    By stripping these vars from the subprocess env, claude falls back to
    its on-disk session credentials and bills against the subscription
    as intended.
    """
    env = dict(os.environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"):
        env.pop(key, None)
    return env


def call_claude(prompt: str, *, timeout_s: int = _DEFAULT_TIMEOUT_S) -> str | None:
    """Invoke ``claude --print`` with ``prompt``; return stdout on success.

    Returns ``None`` on any failure (binary missing, timeout, non-zero
    exit). Caller should fall back to Ollama via :func:`call_ollama` so
    the routine never blocks the flywheel on a single LLM-provider outage.
    """
    bin_path = resolve_claude_bin()
    try:
        result = subprocess.run(
            [bin_path, "--print"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
            env=claude_subprocess_env(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("claude --print unavailable (bin=%s): %s", bin_path, exc)
        return None
    if result.returncode != 0:
        # Log stdout too: the CLI has been observed exiting 1 with EMPTY
        # stderr (2026-07-28 lessons-synth failure was undiagnosable from the
        # stderr-only line), and its error text often lands on stdout.
        # Newlines escaped so the warning stays one greppable journal line.
        logger.warning(
            "claude --print exited %d (bin=%s): stderr=%s stdout=%s",
            result.returncode,
            bin_path,
            (result.stderr or "")[:200].replace("\n", "\\n"),
            (result.stdout or "")[:200].replace("\n", "\\n"),
        )
        return None
    return result.stdout


def call_ollama(
    prompt: str,
    *,
    model: str | None = None,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
    base_url: str | None = None,
    refuse_over_context: bool = False,
) -> str | None:
    """Free local fallback when claude is unavailable.

    Hits Ollama's ``/api/generate`` over HTTP. Lookup order for model:

    1. ``model`` arg (explicit caller override).
    2. ``SIBYL_OLLAMA_MODEL`` env var.
    3. ``qwen2.5:7b`` — default model pulled on gmk for routine use.

    Returns ``None`` on any failure (ollama down, model not pulled,
    timeout, malformed response).

    ``refuse_over_context=True`` returns ``None`` WITHOUT calling Ollama when
    :func:`ollama_context_overflow` says the prompt will not fit, so the
    server never silently truncates it. Off by default: the byte bound is a
    deliberate over-count (prose runs ~4 chars/token) and would refuse some
    prompts that fit.
    """
    import urllib.error
    import urllib.request

    base = base_url or os.environ.get("SIBYL_OLLAMA_URL", _DEFAULT_OLLAMA_URL)
    chosen_model = model or os.environ.get("SIBYL_OLLAMA_MODEL", _DEFAULT_OLLAMA_MODEL)

    if refuse_over_context:
        overflow = ollama_context_overflow(prompt)
        if overflow is not None:
            logger.warning("ollama call refused (model=%s): %s", chosen_model, overflow)
            return None

    body = json.dumps(
        {
            "model": chosen_model,
            "prompt": prompt,
            "stream": False,
            "options": {"temperature": 0.2, "num_ctx": OLLAMA_NUM_CTX},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/api/generate",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        logger.warning("ollama call failed (model=%s, base=%s): %s", chosen_model, base, exc)
        return None
    text = payload.get("response")
    if not isinstance(text, str) or not text.strip():
        logger.warning("ollama returned empty response (model=%s)", chosen_model)
        return None
    return text


def record_provider_use(provider: str, *, ok: bool) -> None:
    """Append a single LLM-call outcome to the dashboard-visible counter.

    ``data/llm_provider_stats.json`` keeps running totals so the dashboard
    can surface "preferred provider (claude) failed N times in last 24h,
    falling back to ollama." If claude starts silently failing (billing
    leak, expired session), the operator sees it on the dashboard rather
    than discovering it days later.

    Best-effort: any IO failure is swallowed — the counter is observability,
    not a correctness primitive.
    """
    try:
        _PROVIDER_COUNTER_PATH.parent.mkdir(parents=True, exist_ok=True)
        if _PROVIDER_COUNTER_PATH.is_file():
            stats = json.loads(_PROVIDER_COUNTER_PATH.read_text())
        else:
            stats = {"by_provider": {}, "last_call": {}}
        bp = stats.setdefault("by_provider", {})
        bucket = bp.setdefault(provider, {"ok": 0, "fail": 0})
        bucket["ok" if ok else "fail"] += 1
        stats["last_call"] = {
            "provider": provider,
            "ok": ok,
            "ts": datetime.now(UTC).isoformat(),
        }
        _PROVIDER_COUNTER_PATH.write_text(json.dumps(stats, indent=2))
    except OSError:
        logger.debug("could not write provider counter", exc_info=True)


def call_llm(
    prompt: str,
    *,
    timeout_s: int = _DEFAULT_TIMEOUT_S,
    refuse_ollama_over_context: bool = False,
) -> tuple[str | None, str]:
    """Try claude (Max plan subscription) first, fall back to local Ollama.

    ``refuse_ollama_over_context=True`` checks :func:`ollama_context_overflow`
    after claude fails; an over-context prompt is not sent to Ollama and the
    call returns ``(None, OLLAMA_REFUSED_PROVIDER)``, recorded as
    ``ollama_refused`` (not as an Ollama failure). The caller can name the
    reason with :func:`ollama_context_overflow` on the same prompt.

    Returns ``(text, provider_label)``. ``text`` is ``None`` only if BOTH
    providers failed (or Ollama was refused). ``provider_label`` is one of
    ``"claude"``, ``"ollama"``, ``"ollama_refused"``, or ``"none"`` for the
    all-providers-failed case.

    Records each attempted call to ``data/llm_provider_stats.json`` for
    dashboard surfacing.
    """
    out = call_claude(prompt, timeout_s=timeout_s)
    if out is not None:
        record_provider_use("claude", ok=True)
        return out, "claude"
    record_provider_use("claude", ok=False)

    if refuse_ollama_over_context:
        overflow = ollama_context_overflow(prompt)
        if overflow is not None:
            logger.warning("ollama call refused after claude failed: %s", overflow)
            record_provider_use(OLLAMA_REFUSED_PROVIDER, ok=False)
            return None, OLLAMA_REFUSED_PROVIDER

    out = call_ollama(prompt, timeout_s=timeout_s, refuse_over_context=refuse_ollama_over_context)
    if out is not None:
        record_provider_use("ollama", ok=True)
        return out, "ollama"
    record_provider_use("ollama", ok=False)
    return None, "none"

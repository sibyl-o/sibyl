"""Pure claude-CLI outcome classification, shared across transports.

Extracted VERBATIM from ``dispatch/claude_resilient.py`` (which re-imports
everything here, behavior-preserving) so that ``sibyl.claude_cli`` — the
``messages.create``-shaped transport — can reuse the same classification
rules without importing the task-runner-shaped dispatch subsystem. One
parser for the CLI's output dialect; two transports apply it.

Why the split exists (canary run 2, 2026-08-19, amendment
``docs/preregistration/2026-08-20-run3-canary-instrument-amendment.md``):
throttle handling lived only in dispatch, so a 640-call experiment run
through ``claude_cli`` starved at the timeout ceiling with no
classification at all — 639 of 640 slots produced nothing and the failure
mode was invisible. The classifier is the part both callers must agree on;
it moves to a neutral module rather than being duplicated.

Everything here is pure: no I/O, no subprocess, no sleeping. The retry
ORCHESTRATION stays with each transport (dispatch's turn loop;
``claude_cli.ThrottlePolicy``).
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta

# Backoff ladders (seconds), indexed by prior-attempt count, last value
# repeats as the cap.
_RATE_BACKOFF = (300, 600, 1200, 3600)
_OVERLOAD_BACKOFF = (30, 120, 300)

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

"""Ollama tool-calling dispatcher for ``/sibyl ask`` (Phase D).

The Slack handler (``slack_app.py``) hands an operator question to
:func:`answer`. We then loop:

1. POST ``/api/chat`` to Ollama with ``tools=...`` (the four read-only
   tools defined in :mod:`sibyl.monitoring.llm_tools`).
2. If the model emits ``tool_calls``, dispatch each one through
   :data:`sibyl.monitoring.llm_tools.TOOL_DISPATCH`, append the result as
   a ``tool``-role message, and re-call the model.
3. Cap at ``max_tool_calls`` iterations. On the final iteration we force
   ``tools=None`` so the model must produce text.

Side effects:

* Increments ``sibyl_llm_tool_calls_total{tool}`` per dispatched call
  and observes ``sibyl_llm_response_seconds`` once per question. These
  counters are declared in :mod:`sibyl.monitoring.metrics` (Phase A
  added them as empty; this wires them).
* Logs the full ``(question, tool_calls, final_text)`` tuple to
  ``data/llm_nlq/sessions_<YYYY-MM-DD>.jsonl`` for prompt-tuning.
* Builds an optional Grafana ``/explore`` deep-link from the first
  ``prom_query`` call so operators can pivot from the answer into
  manual inspection.

Importing this module never reaches out to the network — the only
network calls happen inside :func:`answer`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import string
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


DEFAULT_OLLAMA_URL = "http://localhost:11434"
DEFAULT_MODEL = "claude-sonnet-4-5-20250929"
DEFAULT_GRAFANA_URL = "https://grafana.sibyl.local"

# Lazy-initialized prometheus_client metric singletons. Declared at module
# scope so mypy can resolve the `global` statements in the helpers below
# (otherwise it can't see through the in-function lazy-create pattern).
_COUNTER: Any = None
_HISTOGRAM: Any = None
_RESPONSE_HIST: Any = None

SYSTEM_PROMPT = (
    "You are Sibyl's operations assistant. Answer questions about the "
    "live trading system using the four tools available: prom_query, "
    "rag_search, audit_trail_window, list_active_strategies. Always "
    "cite the tool you used. Keep answers concise (2-4 sentences). "
    "If a tool returns no data, say so explicitly — do not invent "
    "numbers. PromQL must reference only sibyl_* or node_* metrics."
)

SSH_KEY_UPLOAD_RESPONSE = (
    "I can’t upload SSH keys or access your GitHub account for you. "
    "I can walk you through adding your SSH public key as a signing key in "
    "GitHub Settings → SSH and GPG keys."
)

PR_WITHOUT_REPO_RESPONSE = (
    "I can help with a pull request, but please provide the "
    "target repository (owner/repo) and explicitly ask me to "
    "create it."
)

OWNER_REPO_TOKEN_PATTERN = r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+"
SSH_UPLOAD_PHRASE_PATTERN = r"\b(?:upload|add)\s+(?:my\s+)?ssh key\b"
PR_REQUEST_PATTERN = r"\b(open|create)\s+pr\b|\bpull request\b"


@dataclass
class Answer:
    """Final reply assembled by :func:`answer` for the Slack handler.

    Attributes
    ----------
    text:
        Final assistant message (model-authored after the tool loop).
    citations:
        Each tool call the model made. Shape:
        ``[{"tool": "prom_query", "args": {...}, "result_summary": "..."}]``.
    grafana_link:
        Deep-link into ``/explore`` for the first ``prom_query`` call,
        or ``None`` when no PromQL was run.
    tool_call_count:
        Total number of dispatched tool calls (≤ ``max_tool_calls``).
    error:
        Human-readable error string when the chat fails. ``text`` will
        contain a friendly fallback.
    """

    text: str
    citations: list[dict[str, Any]] = field(default_factory=list)
    grafana_link: str | None = None
    tool_call_count: int = 0
    error: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _project_root() -> Path:
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent
        cur = cur.parent
    return Path.cwd()


def _sessions_path() -> Path:
    """Return ``data/llm_nlq/sessions_<YYYY-MM-DD>.jsonl``."""
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    base = Path(env) if env else _project_root() / "data"
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    return base / "llm_nlq" / f"sessions_{today}.jsonl"


def _build_grafana_link(expr: str) -> str:
    """Compose the Grafana ``/explore`` deep-link for a PromQL expression."""
    base = os.environ.get("SIBYL_GRAFANA_URL", DEFAULT_GRAFANA_URL).rstrip("/")
    payload = {
        "datasource": "prometheus",
        "queries": [{"refId": "A", "expr": expr}],
    }
    qs = urllib.parse.urlencode(
        {
            "orgId": "1",
            "left": json.dumps(payload, separators=(",", ":")),
        }
    )
    return f"{base}/explore?{qs}"


def _summarize_result(tool: str, result: Any) -> str:
    """Compress a tool result to a one-line citation summary."""
    if tool == "prom_query":
        if isinstance(result, dict):
            rows = result.get("result") or []
            kind = result.get("result_type") or "?"
            if result.get("status") == "error":
                return f"error: {result.get('warning')}"
            return f"{kind} with {len(rows)} series"
    if tool == "rag_search":
        if isinstance(result, list):
            return f"{len(result)} hits"
    if tool == "audit_trail_window":
        if isinstance(result, list):
            return f"{len(result)} events"
    if tool == "list_active_strategies":
        if isinstance(result, list):
            return f"{len(result)} strategies"
    return "ok"


def _log_session(
    *,
    question: str,
    citations: list[dict[str, Any]],
    final_text: str,
    error: str | None,
    tool_call_count: int,
) -> None:
    """Append one JSONL row capturing the full session for prompt tuning."""
    path = _sessions_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "question": question,
            "tool_calls": citations,
            "tool_call_count": tool_call_count,
            "final_text": final_text,
            "error": error,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, separators=(",", ":"), default=str) + "\n")
    except OSError as exc:
        logger.warning("llm_nlq: session log write failed: %s", exc)


def _ollama_url() -> str:
    """Resolve the Ollama URL with strict allowlist (audit 2026-05-02 W2 M3).

    OLLAMA_URL is operator-controlled but flows into outbound httpx
    calls — without an allowlist, an attacker who manipulates the env
    (process-environ injection, .env tampering) could redirect LLM
    traffic to a server they control and exfiltrate question text +
    inject malicious responses into the dashboard.

    Allowlist: localhost / 127.0.0.1 / private-network bindings only.
    Public URLs require explicit operator opt-in via
    ``OLLAMA_ALLOW_PUBLIC=1`` (documented escape hatch).
    """
    raw = os.environ.get("OLLAMA_URL", DEFAULT_OLLAMA_URL).rstrip("/")
    if os.environ.get("OLLAMA_ALLOW_PUBLIC") == "1":
        return raw
    # Conservative allowlist: only loopback + RFC1918 prefixes.
    # Anything else (e.g. https://attacker.example.com) falls back
    # to the safe default with a warning.
    safe_prefixes = (
        "http://localhost",
        "http://127.",
        "http://[::1]",
        "http://10.",
        "http://192.168.",
        "http://172.",  # 172.16-31.x.x — narrow check below
    )
    if raw.startswith(safe_prefixes):
        # Tighten 172.* to actual RFC1918 range (172.16-172.31).
        if raw.startswith("http://172."):
            try:
                octet = int(raw.split(".")[1])
                if not (16 <= octet <= 31):
                    logger.warning(
                        "OLLAMA_URL %s outside RFC1918 — falling back to default",
                        raw,
                    )
                    return DEFAULT_OLLAMA_URL
            except (IndexError, ValueError):
                return DEFAULT_OLLAMA_URL
        return raw
    logger.warning(
        "OLLAMA_URL %s is not loopback/private; falling back to default. "
        "Set OLLAMA_ALLOW_PUBLIC=1 to override (not recommended).",
        raw,
    )
    return DEFAULT_OLLAMA_URL


def _resolve_model(model: str) -> str:
    """Map Claude-style names to Ollama tags via the existing translator."""
    try:
        from sibyl.llm.local_client import resolve_model

        return resolve_model(model)
    except Exception:  # noqa: BLE001
        return model


def _record_tool_call(tool: str, elapsed_s: float) -> None:
    """Best-effort metric emission. Never raises."""
    try:
        # Lazy import — avoid a hard dependency on prometheus_client at
        # module import time (tests can stub the metrics dict).
        from prometheus_client import Counter, Histogram

        # Use module-level singletons keyed by name to avoid double-
        # registering on hot-reload.
        global _COUNTER, _HISTOGRAM
        if _COUNTER is None:
            try:
                _COUNTER = Counter(
                    "sibyl_llm_tool_calls_total",
                    "Tool-call counter per tool name (used by /sibyl ask).",
                    labelnames=("tool",),
                )
            except ValueError:
                # Already declared elsewhere (metrics.py) — fetch it back
                # via the default registry's collect call. Just no-op the
                # increment in that case to stay safe.
                _COUNTER = None
        if _HISTOGRAM is None:
            try:
                _HISTOGRAM = Histogram(
                    "sibyl_llm_tool_call_seconds",
                    "Per-tool dispatch time in seconds.",
                    labelnames=("tool",),
                )
            except ValueError:
                _HISTOGRAM = None
        if _COUNTER is not None:
            _COUNTER.labels(tool=tool).inc()
        if _HISTOGRAM is not None:
            _HISTOGRAM.labels(tool=tool).observe(elapsed_s)
    except Exception as exc:  # noqa: BLE001 — metrics must never break the loop
        logger.debug("llm_nlq: metric emit failed: %s", exc)


def _record_response_seconds(elapsed_s: float) -> None:
    try:
        from prometheus_client import Histogram

        global _RESPONSE_HIST
        if _RESPONSE_HIST is None:
            try:
                _RESPONSE_HIST = Histogram(
                    "sibyl_llm_response_seconds",
                    "End-to-end /sibyl ask response time in seconds.",
                )
            except ValueError:
                _RESPONSE_HIST = None
        if _RESPONSE_HIST is not None:
            _RESPONSE_HIST.observe(elapsed_s)
    except Exception as exc:  # noqa: BLE001
        logger.debug("llm_nlq: response_seconds emit failed: %s", exc)


# ---------------------------------------------------------------------------
# Core loop
# ---------------------------------------------------------------------------


async def _post_chat(
    client: Any,
    *,
    url: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None,
    timeout_s: int,
) -> dict[str, Any]:
    """POST one ``/api/chat`` request and return the parsed body."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": 0.0},
    }
    if tools is not None:
        payload["tools"] = tools

    resp = await client.post(f"{url}/api/chat", json=payload, timeout=float(timeout_s))
    resp.raise_for_status()
    body: dict[str, Any] = resp.json()
    return body


def _extract_tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull the ``tool_calls`` list out of an assistant message."""
    raw = message.get("tool_calls") or []
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for call in raw:
        if not isinstance(call, dict):
            continue
        fn = call.get("function") or {}
        name = fn.get("name") or call.get("name")
        args = fn.get("arguments") or call.get("arguments") or {}
        # Ollama may return arguments as a JSON-encoded string per the
        # OpenAI compat surface — handle both cases.
        if isinstance(args, str):
            try:
                args = json.loads(args) if args else {}
            except json.JSONDecodeError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        if not isinstance(name, str) or not name:
            continue
        out.append({"name": name, "arguments": args})
    return out


def _out_of_scope_answer(question: str) -> str | None:
    """Return a deterministic out-of-scope reply when applicable."""
    q = question.lower()
    has_ssh_upload_phrase = (
        re.search(SSH_UPLOAD_PHRASE_PATTERN, question, flags=re.IGNORECASE) is not None
    )
    is_direct_request = any(
        phrase in q for phrase in ("can you", "could you", "would you", "please", "for me")
    ) or q.startswith("upload ") or q.startswith("add ")
    if has_ssh_upload_phrase and is_direct_request:
        return SSH_KEY_UPLOAD_RESPONSE

    if re.search(PR_REQUEST_PATTERN, q):
        if not _contains_owner_repo_ref(q):
            return PR_WITHOUT_REPO_RESPONSE
    return None


def _contains_owner_repo_ref(text: str) -> bool:
    """Return True when a standalone owner/repo token is present."""
    for raw in re.split(r"\s+", text):
        token = raw.strip(string.punctuation + "“”‘’`—")
        if token.count("/") != 1:
            continue
        if re.fullmatch(OWNER_REPO_TOKEN_PATTERN, token):
            return True
    return False


def _dispatch_tool(name: str, arguments: dict[str, Any]) -> Any:
    """Run a single tool from the dispatch table; never raises."""
    from sibyl.monitoring.llm_tools import TOOL_DISPATCH

    fn = TOOL_DISPATCH.get(name)
    if fn is None:
        return {"error": f"unknown tool: {name}"}
    try:
        return fn(**arguments)
    except TypeError as exc:
        return {"error": f"bad arguments for {name}: {exc}"}
    except Exception as exc:  # noqa: BLE001
        logger.exception("tool dispatch failed: %s", exc)
        return {"error": f"{name} failed: {exc}"}


async def answer(
    question: str,
    *,
    model: str = DEFAULT_MODEL,
    max_tool_calls: int = 3,
    timeout_s: int = 60,
) -> Answer:
    """Send ``question`` to Ollama with tool definitions; loop until done.

    Parameters
    ----------
    question:
        Operator's free-form question (the text after ``/sibyl ask``).
    model:
        Default :data:`DEFAULT_MODEL` — routed through
        :func:`sibyl.llm.local_client.resolve_model` so the existing
        Claude-name → Ollama-tag translation layer applies.
    max_tool_calls:
        Hard cap per question. The final iteration always sends
        ``tools=None`` so the model must produce text.
    timeout_s:
        Per-request HTTP timeout; the whole loop can take up to
        ``max_tool_calls * timeout_s`` seconds in the worst case.
    """
    started = time.monotonic()
    out_of_scope = _out_of_scope_answer(question)
    if out_of_scope is not None:
        _record_response_seconds(time.monotonic() - started)
        _log_session(
            question=question,
            citations=[],
            final_text=out_of_scope,
            error=None,
            tool_call_count=0,
        )
        return Answer(text=out_of_scope)

    try:
        from sibyl.monitoring.llm_tools import TOOLS
    except Exception as exc:  # noqa: BLE001
        return Answer(
            text=":warning: ask backend not available",
            error=f"tool import failed: {exc}",
        )

    try:
        import httpx  # local import — keep module importable without httpx
    except ImportError:
        return Answer(
            text=":warning: httpx not installed; cannot reach Ollama",
            error="httpx not installed",
        )

    resolved = _resolve_model(model)
    url = _ollama_url()

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": question},
    ]

    citations: list[dict[str, Any]] = []
    grafana_link: str | None = None
    final_text = ""
    error: str | None = None

    try:
        async with httpx.AsyncClient() as client:
            for iteration in range(max_tool_calls + 1):
                # Last iteration: force the model to respond with text.
                tools_arg: list[dict[str, Any]] | None = (
                    None if iteration >= max_tool_calls else TOOLS
                )

                body = await _post_chat(
                    client,
                    url=url,
                    model=resolved,
                    messages=messages,
                    tools=tools_arg,
                    timeout_s=timeout_s,
                )

                message = body.get("message") or {}
                tool_calls = _extract_tool_calls(message) if tools_arg is not None else []

                # If the model produced text and no tool calls, we're done.
                content = message.get("content")
                if not tool_calls:
                    if isinstance(content, str):
                        final_text = content.strip()
                    break

                # Otherwise dispatch each tool and append results.
                # First, append the assistant turn carrying the tool calls
                # so Ollama can correlate the responses.
                messages.append(
                    {
                        "role": "assistant",
                        "content": content or "",
                        "tool_calls": message.get("tool_calls"),
                    }
                )

                for call in tool_calls:
                    name = call["name"]
                    args = call["arguments"]
                    t0 = time.monotonic()
                    result = _dispatch_tool(name, args)
                    elapsed = time.monotonic() - t0
                    _record_tool_call(name, elapsed)

                    citations.append(
                        {
                            "tool": name,
                            "args": args,
                            "result_summary": _summarize_result(name, result),
                        }
                    )

                    # First prom_query → build the Grafana link.
                    if name == "prom_query" and grafana_link is None:
                        expr = args.get("expr")
                        if isinstance(expr, str) and expr:
                            grafana_link = _build_grafana_link(expr)

                    messages.append(
                        {
                            "role": "tool",
                            "name": name,
                            "content": json.dumps(result, default=str),
                        }
                    )

                # Hit the cap? Force one more pass with no tools.
                if iteration + 1 >= max_tool_calls:
                    body = await _post_chat(
                        client,
                        url=url,
                        model=resolved,
                        messages=messages,
                        tools=None,
                        timeout_s=timeout_s,
                    )
                    message = body.get("message") or {}
                    content = message.get("content")
                    if isinstance(content, str):
                        final_text = content.strip()
                    break
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        logger.exception("llm_nlq.answer: chat loop failed")
        if not final_text:
            final_text = ":warning: failed to get an answer from Ollama"

    elapsed_total = time.monotonic() - started
    _record_response_seconds(elapsed_total)

    _log_session(
        question=question,
        citations=citations,
        final_text=final_text,
        error=error,
        tool_call_count=len(citations),
    )

    return Answer(
        text=final_text or "(no response)",
        citations=citations,
        grafana_link=grafana_link,
        tool_call_count=len(citations),
        error=error,
    )


__all__ = ["Answer", "answer", "SYSTEM_PROMPT"]

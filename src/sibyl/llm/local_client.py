"""Ollama local LLM backend — anthropic.Anthropic-shaped drop-in.

Routes ``messages.create(...)`` calls to an Ollama server (by default at
``http://localhost:11434``) exposing its OpenAI-compatible chat API.
Intended for signal-classification workloads (news sentiment, regime
detection) where Haiku-level quality is overkill and a local 7-8B
model (llama3.1:8b, qwen2.5:7b) running on a Radeon 780M iGPU via
ROCm is both faster and free.

The response object mirrors the anthropic SDK surface closely enough
that existing callers using ``response.content[0].text``,
``response.usage.input_tokens``, and ``response.model`` keep working
without modification.

Example:

.. code-block:: python

    from sibyl.llm.local_client import OllamaClient
    client = OllamaClient(base_url="http://localhost:11434")
    resp = client.messages.create(
        model="llama3.1:8b",
        max_tokens=512,
        messages=[{"role": "user", "content": "Classify: bullish or bearish?"}],
    )
    print(resp.content[0].text)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreflightFailure:
    """Structured pre-flight verdict: the backend is UNAMBIGUOUSLY unusable.

    Returned by :meth:`OllamaClient.check_available` only for the two
    conclusive failure modes — connection refused/unreachable
    (``backend_down``) or the model confirmed absent from the server's tag
    list (``model_missing``). Everything else (timeouts, 5xx, unparseable
    JSON) is INCONCLUSIVE: a slow-but-alive backend must not abort a batch,
    so those paths log a warning and return ``None`` instead. Consumers
    branch on ``reason`` — never on message substrings.
    """

    reason: Literal["backend_down", "model_missing"]
    message: str


class LLMBackendError(RuntimeError):
    """Base class for expected LLM backend failures (down, timeout, model missing).

    Callers that want to distinguish "the backend is broken" from "unexpected
    code bug" can catch ``LLMBackendError`` specifically. The message is always
    human-readable and descriptive enough without a traceback.
    """


class ProbeTimeout(LLMBackendError):
    """``check_available(raise_on_timeout=True)`` timed out probing ``/api/tags``.

    Only the post-flight probe of ``scripts/overnight_log_review.py`` asks for
    it (#2578): that probe runs after the serial batch has finished, so a
    timeout there means a hung server. The pre-flight never opts in, and for it
    a timeout stays inconclusive (``None``), per the #1851 contract.
    """


class ProbeInconclusive(LLMBackendError):
    """``check_available(raise_on_inconclusive=True)`` swallowed a non-timeout error.

    The default contract returns ``None`` both for "the server answered and the
    model is listed" and for every inconclusive path, so a caller cannot tell
    them apart. The post-flight of ``scripts/overnight_log_review.py`` opts in
    (#2592 fold-1 verify F2) so the run records which one it was. ``kind`` is
    ``transport_error``, ``http_<status>`` or ``unparseable``.
    """

    def __init__(self, message: str, *, kind: str) -> None:
        super().__init__(message)
        self.kind = kind


class OllamaError(LLMBackendError):
    """Raised when the Ollama server is unreachable or returns an error.

    The root cause (original httpx exception, HTTP status, or error body
    from Ollama) is preserved in ``args[0]`` as a human-readable string.
    """


class OllamaReadTimeoutError(OllamaError):
    """Raised when Ollama accepted the request but did not respond within the
    read timeout — the server is alive but slow (model loading, GPU/CPU
    contention). Distinct from a connection error: callers may retry once
    before marking the item aborted. The batch runner does this by default.
    """


# Callers hardcode Claude model names (e.g. ``claude-haiku-4-5-20251001``).
# When routed through the Ollama backend those strings aren't valid model
# tags, so translate them to local equivalents. Prefix match — longest wins.
_CLAUDE_TO_OLLAMA: dict[str, str] = {
    # Haiku-tier: fast, small. Maps to 8B.
    "claude-haiku": "llama3.1:8b",
    "claude-3-haiku": "llama3.1:8b",
    "claude-3-5-haiku": "llama3.1:8b",
    # Sonnet-tier: mid quality. Maps to 70B (no mid-tier local).
    "claude-sonnet": "llama3.3:70b-instruct-q4_K_M",
    "claude-3-sonnet": "llama3.3:70b-instruct-q4_K_M",
    "claude-3-5-sonnet": "llama3.3:70b-instruct-q4_K_M",
    # Opus-tier: top quality. Maps to 70B (biggest we fit).
    "claude-opus": "llama3.3:70b-instruct-q4_K_M",
    "claude-3-opus": "llama3.3:70b-instruct-q4_K_M",
}


# Intent-based routing. New callers can pass one of these in place of a
# concrete model name and get routed to the current best local model for
# that task. Keeps callers decoupled from specific ollama tag versions.
_INTENT_TO_OLLAMA: dict[str, str] = {
    "fast": "llama3.1:8b",
    "quality": "llama3.3:70b-instruct-q4_K_M",
    "reasoning": "llama3.3:70b-instruct-q4_K_M",
    "code": "qwen2.5-coder:32b",
    "vision": "llama3.2-vision:11b",
    "embedding": "nomic-embed-text:latest",
}


def resolve_model(name: str) -> str:
    """Translate a Claude model name or intent string to an Ollama tag.

    Pass-through for anything that already looks like an Ollama model
    (contains ``:`` or isn't in the known translation tables). This lets
    callers that already use Ollama-style names keep working.
    """
    if ":" in name:
        return name
    if name in _INTENT_TO_OLLAMA:
        return _INTENT_TO_OLLAMA[name]
    # Longest-prefix Claude match so claude-3-5-sonnet wins over claude-sonnet.
    for prefix in sorted(_CLAUDE_TO_OLLAMA, key=len, reverse=True):
        if name.startswith(prefix):
            return _CLAUDE_TO_OLLAMA[prefix]
    return name


@dataclass
class _OllamaUsage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class _OllamaTextBlock:
    text: str
    type: str = "text"


@dataclass
class _OllamaResponse:
    content: list[_OllamaTextBlock]
    usage: _OllamaUsage = field(default_factory=_OllamaUsage)
    model: str = ""
    stop_reason: str = "end_turn"


class _MessagesProxy:
    """Exposes ``.create(model=, max_tokens=, messages=, ...)`` on the client."""

    def __init__(self, client: OllamaClient) -> None:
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
    ) -> _OllamaResponse:
        return self._client._invoke(
            model=model,
            max_tokens=max_tokens,
            messages=messages,
            temperature=temperature,
            system=system,
        )


#: The context window sent with every request (``SIBYL_OLLAMA_NUM_CTX`` overrides it).
DEFAULT_NUM_CTX = 12_288


class OllamaClient:
    """Drop-in ``anthropic.Anthropic``-shaped client backed by Ollama.

    Parameters
    ----------
    base_url:
        Ollama server base URL. Defaults to ``http://localhost:11434``.
    connect_timeout:
        Seconds to wait for the TCP connection.
    read_timeout:
        Seconds to wait for the model to produce a response. Local 7-8B
        models on an iGPU can take 30-90s for long prompts, so the
        default is generous.
    """

    def __init__(
        self,
        base_url: str | None = None,
        connect_timeout: float | None = None,
        read_timeout: float | None = None,
        api_key: str | None = None,  # Accepted for SDK signature compat; unused.
        **_kwargs: Any,
    ) -> None:
        # Env overrides for production tuning (gmk runs CPU-only ollama
        # which can take 3-5min on a 7B for long prompts):
        #   SIBYL_OLLAMA_URL → base_url
        #   SIBYL_OLLAMA_READ_TIMEOUT → read_timeout (seconds)
        #   SIBYL_OLLAMA_CONNECT_TIMEOUT → connect_timeout
        #   SIBYL_OLLAMA_NUM_CTX → num_ctx (context window, tokens)
        import os as _os

        # Ollama's default context is 4,096 tokens, and it silently TRUNCATES a
        # longer prompt (keeping only its start). The overnight log review sends
        # 4.5k-10.3k-token prompts, so 19-22 of 71 units came back unparseable
        # every night (2026-10-10 triage). 12,288 holds the longest seen plus
        # the reply.
        try:
            self._num_ctx = int(_os.environ.get("SIBYL_OLLAMA_NUM_CTX", str(DEFAULT_NUM_CTX)))
        except ValueError:
            self._num_ctx = DEFAULT_NUM_CTX
        if self._num_ctx <= 0:  # PR #2530 review: 0 or negative is not a context size
            self._num_ctx = DEFAULT_NUM_CTX
        if base_url is None:
            base_url = _os.environ.get("SIBYL_OLLAMA_URL", "http://localhost:11434")
        if read_timeout is None:
            try:
                read_timeout = float(_os.environ.get("SIBYL_OLLAMA_READ_TIMEOUT", "300"))
            except ValueError:
                read_timeout = 300.0
        if connect_timeout is None:
            try:
                connect_timeout = float(_os.environ.get("SIBYL_OLLAMA_CONNECT_TIMEOUT", "10"))
            except ValueError:
                connect_timeout = 10.0
        self._base_url = base_url.rstrip("/")
        self._timeout = httpx.Timeout(
            connect=connect_timeout, read=read_timeout, write=connect_timeout, pool=connect_timeout
        )
        self.messages = _MessagesProxy(self)

    # -- internal --------------------------------------------------------

    def _build_messages(
        self,
        messages: list[dict[str, Any]],
        system: str | None,
    ) -> list[dict[str, Any]]:
        """Transform anthropic-shaped messages to Ollama chat format.

        Anthropic passes ``system`` as a top-level kwarg; Ollama expects
        it as the first message with ``role="system"``. Multi-modal
        content blocks (list-of-dicts) are flattened to concatenated text.
        """
        out: list[dict[str, Any]] = []
        if system:
            out.append({"role": "system", "content": system})
        for m in messages:
            role = m.get("role") or "user"
            content = m.get("content", "")
            if isinstance(content, list):
                content = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
            out.append({"role": role, "content": content})
        return out

    def check_available(
        self,
        model: str | None = None,
        *,
        raise_on_timeout: bool = False,
        raise_on_inconclusive: bool = False,
    ) -> PreflightFailure | None:
        """Check Ollama server reachability and optional model availability.

        Returns ``None`` to proceed, or a :class:`PreflightFailure` for the
        ONLY two conclusive failure modes:

        - ``backend_down`` — connection refused/unreachable (nothing is
          listening; every subsequent call is guaranteed to fail), or
        - ``model_missing`` — the resolved tag is confirmed absent from the
          server's ``/api/tags`` list.

        Everything else is INCONCLUSIVE and returns ``None`` with a warning:
        read/connect/pool timeouts (a slow-but-alive Ollama is the current
        production scenario — ``ReadTimeout`` subclasses ``httpx.HTTPError``
        and must NOT be classified as down), HTTP 5xx from ``/api/tags`` (the
        server is alive — it spoke HTTP), and unparseable or odd-shaped JSON.
        Slowness is owned by the caller's circuit breaker and time budget,
        not by this pre-flight. Never raises — structurally: every fallible
        step runs inside a guard — except that ``raise_on_timeout=True`` turns
        a timeout into :class:`ProbeTimeout` (a post-batch caller's opt-in; the
        default leaves the pre-flight contract unchanged), and
        ``raise_on_inconclusive=True`` turns every other inconclusive path into
        :class:`ProbeInconclusive`.

        Parameters
        ----------
        model:
            Claude-style or Ollama-style model name.  If provided, the tag is
            resolved via :func:`resolve_model` and verified against the
            server's ``/api/tags`` model list.  Pass ``None`` to test
            reachability only.
        raise_on_timeout:
            Raise :class:`ProbeTimeout` on a connect/read/write/pool timeout
            instead of returning ``None``. Every other path is unchanged.
        raise_on_inconclusive:
            Raise :class:`ProbeInconclusive` on a non-timeout transport error,
            a non-200 status, or a body whose model list cannot be read,
            instead of returning ``None``. A timeout is governed by
            ``raise_on_timeout`` alone; conclusive verdicts are unchanged.
        """
        tags_url = f"{self._base_url}/api/tags"
        # Short read timeout: /api/tags returns a tiny JSON payload immediately.
        # Use the same connect timeout as normal calls. Deliberately NOT reusing
        # the main client's transport config — this is a localhost daemon probe.
        check_timeout = httpx.Timeout(connect=self._timeout.connect, read=5.0, write=5.0, pool=5.0)
        try:
            with httpx.Client(timeout=check_timeout) as http:
                resp = http.get(tags_url)
        except httpx.ConnectError:
            # Nothing listening — the one unambiguous "down" signal.
            return PreflightFailure(
                reason="backend_down",
                message=f"Ollama not reachable at {self._base_url} (connection refused)",
            )
        except httpx.TimeoutException as exc:
            if raise_on_timeout:
                raise ProbeTimeout(
                    f"Ollama probe of {tags_url} timed out ({type(exc).__name__}: {exc})"
                ) from exc
            # Connect/read/write/pool timeout — slow or loaded, not proven down
            # (starved accept queues stall the TCP handshake on an alive box).
            logger.warning(
                "ollama pre-flight: timeout probing %s (%s: %s) — inconclusive, proceeding",
                tags_url,
                type(exc).__name__,
                exc,
            )
            return None
        except Exception as exc:  # noqa: BLE001 — pre-flight never raises, structurally
            # Any other transport/protocol weirdness: inconclusive, never raise.
            if raise_on_inconclusive:
                raise ProbeInconclusive(
                    f"Ollama probe of {tags_url} failed ({type(exc).__name__}: {exc})",
                    kind="transport_error",
                ) from exc
            logger.warning(
                "ollama pre-flight: error probing %s (%s: %s) — inconclusive, proceeding",
                tags_url,
                type(exc).__name__,
                exc,
            )
            return None

        if resp.status_code != 200:
            # The server answered HTTP — it is alive, whatever the status says.
            if raise_on_inconclusive:
                raise ProbeInconclusive(
                    f"Ollama probe of {tags_url} returned HTTP {resp.status_code}",
                    kind=f"http_{resp.status_code}",
                )
            logger.warning(
                "ollama pre-flight: /api/tags returned HTTP %d — server alive, proceeding",
                resp.status_code,
            )
            return None

        if model is None:
            return None

        try:
            # resolve_model inside the guard: a raise anywhere in this method
            # must degrade to "inconclusive", never crash the caller.
            resolved = resolve_model(model)
            data = resp.json()
            available = {m.get("name", "") for m in data.get("models", [])}
            # Ollama names include the tag suffix (e.g. "llama3.1:8b"); also
            # accept a bare name matching "name:latest".
            if resolved not in available and f"{resolved}:latest" not in available:
                return PreflightFailure(
                    reason="model_missing",
                    message=(
                        f"model '{resolved}' not available in Ollama (run: ollama pull {resolved})"
                    ),
                )
        except Exception as exc:  # noqa: BLE001 — pre-flight never raises, structurally
            # Null/list/str bodies raise AttributeError on .get; non-dict model
            # entries likewise. Server is at least reachable — inconclusive.
            if raise_on_inconclusive:
                raise ProbeInconclusive(
                    f"Ollama probe of {tags_url}: model list unreadable "
                    f"({type(exc).__name__}: {exc})",
                    kind="unparseable",
                ) from exc
            logger.warning(
                "ollama pre-flight: could not verify model list (%s: %s) — proceeding",
                type(exc).__name__,
                exc,
            )
            return None

        return None

    def _invoke(
        self,
        *,
        model: str,
        max_tokens: int,
        messages: list[dict[str, Any]],
        temperature: float,
        system: str | None,
    ) -> _OllamaResponse:
        resolved = resolve_model(model)
        if resolved != model:
            logger.debug("ollama: translated model %r -> %r", model, resolved)
        payload = {
            "model": resolved,
            "messages": self._build_messages(messages, system),
            "stream": False,
            "options": {
                "temperature": temperature,
                # Ollama caps output by num_predict; map anthropic's
                # max_tokens onto it. -1 would mean no cap.
                "num_predict": int(max_tokens),
                "num_ctx": self._num_ctx,
            },
        }
        url = f"{self._base_url}/api/chat"

        try:
            with httpx.Client(timeout=self._timeout) as http:
                resp = http.post(url, json=payload)
        except httpx.ConnectTimeout as exc:
            raise OllamaError(f"Ollama connection timeout to {self._base_url}: {exc}") from exc
        except httpx.ReadTimeout as exc:
            raise OllamaReadTimeoutError(
                f"Ollama read timeout after {self._timeout.read}s: {exc}"
            ) from exc
        except httpx.ConnectError as exc:
            raise OllamaError(f"Ollama connection refused at {self._base_url}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise OllamaError(f"Ollama HTTP error: {exc}") from exc

        if resp.status_code != 200:
            # Ollama returns errors as {"error": "model 'foo' not found, try pulling it first"}
            try:
                body = resp.json()
                err_msg = body.get("error") if isinstance(body, dict) else None
            except ValueError:
                err_msg = None
            detail = err_msg or resp.text[:500]
            raise OllamaError(f"Ollama returned HTTP {resp.status_code}: {detail}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise OllamaError(f"Ollama returned non-JSON body: {resp.text[:500]}") from exc

        # Ollama /api/chat response envelope:
        # {"model": "...", "message": {"role": "assistant", "content": "..."},
        #  "done": true, "prompt_eval_count": N, "eval_count": N, ...}
        message = data.get("message") or {}
        text = str(message.get("content", ""))
        usage = _OllamaUsage(
            input_tokens=int(data.get("prompt_eval_count", 0) or 0),
            output_tokens=int(data.get("eval_count", 0) or 0),
        )
        return _OllamaResponse(
            content=[_OllamaTextBlock(text=text)],
            usage=usage,
            model=str(data.get("model", model)),
        )

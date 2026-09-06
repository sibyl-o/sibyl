"""Serial LLM batch runner for overnight jobs.

Tokens/second is not a constraint for the GMK/Ollama jobs — the whole
premise of the overnight tier is that the 70B model can take minutes per
item because the job only runs once a day. This helper iterates items
synchronously, formats them via a prompt template, calls the LLM, and
parses a JSON schema out of the response (falling back gracefully if
the model returns malformed JSON).

Usage:
    >>> results = run_batch(
    ...     items=[{"svc": "foo", "logs": "..."}],
    ...     prompt_template="Scan logs for {svc}:\\n{logs}",
    ...     schema={"service": str, "anomaly_score": int, "summary": str},
    ... )
    >>> [r.parsed for r in results]
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sibyl.llm.local_client import LLMBackendError as _LLMBackendError
from sibyl.llm.local_client import OllamaReadTimeoutError as _OllamaReadTimeoutError

logger = logging.getLogger(__name__)

# Default overnight model. Routed by OllamaClient.resolve_model() to
# ``llama3.3:70b-instruct-q4_K_M`` on the GMK box.
DEFAULT_MODEL = "claude-haiku-4-5-20251001"
DEFAULT_MAX_TOKENS = 1024
DEFAULT_TEMPERATURE = 0.0

# Circuit breaker. Once this many LLM calls fail back-to-back, the backend is
# clearly down or hung (e.g. Ollama accepting the TCP connection but never
# answering, so every call eats its full read timeout). Continuing only burns
# the rest of the batch against a dead server — for an overnight oneshot that
# means grinding past ``TimeoutStartSec`` until systemd SIGTERMs it, producing
# *zero* output. We instead stop early and return the untried items as
# ``aborted`` results (one per input item, never silently dropped). A single
# success resets the counter. 0 disables the breaker. See OPS_TICKET #1301.
DEFAULT_MAX_CONSECUTIVE_FAILURES = 5

# Match the first balanced JSON object (``{...}``) in a response. The
# 70B sometimes wraps its answer in prose or markdown code fences; we
# strip both.
_JSON_OBJ_RE = re.compile(r"\{.*\}", re.DOTALL)
_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)\s*```", re.DOTALL)


@dataclass
class BatchResult:
    """One item's result.

    ``parsed`` is ``None`` if the model output did not contain a JSON
    object matching the schema; the raw text is always in ``raw``.
    """

    item: Any
    raw: str
    parsed: dict[str, Any] | None = None
    error: str | None = None
    elapsed_s: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def _format_prompt(template: str, item: Any) -> str:
    """Render prompt template with item variables.

    Accepts:
      - ``str`` template + dict item: ``template.format(**item)``
      - ``str`` template + non-dict item: ``template.format(item=item)``
      - Callable template: ``template(item)``
    """
    if callable(template):
        result: str = template(item)
        return result
    if isinstance(item, Mapping):
        try:
            return template.format(**item)
        except (KeyError, IndexError):
            return template.format(item=item)
    return template.format(item=item)


def _extract_json(text: str) -> dict[str, Any] | None:
    """Try to extract a JSON object from a free-form LLM response."""
    if not text:
        return None
    # Strip markdown fences first (``` or ```json).
    fence = _CODE_FENCE_RE.search(text)
    candidate = fence.group(1) if fence else text
    # Direct parse attempt.
    candidate = candidate.strip()
    try:
        parsed = json.loads(candidate)
    except (json.JSONDecodeError, ValueError):
        match = _JSON_OBJ_RE.search(candidate)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
        except (json.JSONDecodeError, ValueError):
            return None
    if isinstance(parsed, dict):
        return parsed
    return None


def _coerce_to_schema(
    parsed: dict[str, Any] | None,
    schema: Mapping[str, type] | None,
) -> dict[str, Any] | None:
    """Best-effort cast parsed fields to types declared in ``schema``.

    Missing keys are filled with the zero-value for their type. Extra
    keys pass through untouched.
    """
    if parsed is None:
        return None
    if not schema:
        return parsed
    coerced: dict[str, Any] = dict(parsed)
    for key, typ in schema.items():
        if key not in coerced:
            coerced[key] = typ() if callable(typ) else None
            continue
        val = coerced[key]
        try:
            if typ is int and not isinstance(val, bool):
                coerced[key] = int(val)
            elif typ is float:
                coerced[key] = float(val)
            elif typ is str:
                coerced[key] = str(val) if val is not None else ""
            elif typ is bool:
                coerced[key] = bool(val)
        except (TypeError, ValueError):
            # Leave as-is; caller can decide whether to skip or not.
            pass
    return coerced


def run_batch(
    items: Iterable[Any],
    prompt_template: Any,
    schema: Mapping[str, type] | None = None,
    *,
    model: str = DEFAULT_MODEL,
    max_concurrency: int = 1,
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES,
    max_total_seconds: float | None = None,
    max_retries_on_timeout: int = 1,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    temperature: float = DEFAULT_TEMPERATURE,
    system: str | None = None,
    client: Any = None,
    now: Callable[[], float] = time.monotonic,
) -> list[BatchResult]:
    """Iterate ``items``, call the LLM serially, return parsed results.

    Parameters
    ----------
    items:
        Iterable of dicts (or other) to substitute into ``prompt_template``.
    prompt_template:
        ``str`` with ``{field}`` placeholders (``.format(**item)``), or a
        callable ``fn(item) -> str`` for custom rendering.
    schema:
        Optional mapping ``{"key": type}`` used to coerce parsed JSON
        fields. If ``None``, JSON is returned as-is.
    model:
        Claude-style model name. The Sibyl translation layer (see
        ``sibyl.llm.local_client.resolve_model``) routes ``claude-*`` to
        an appropriate local Ollama tag.
    max_concurrency:
        Currently 1 (serial). The param is present for forward-compat
        but parallelism is not wired — overnight tokens/s is irrelevant.
    max_consecutive_failures:
        Circuit breaker. After this many LLM calls fail in a row, stop and
        return the remaining items as ``aborted`` results instead of
        hammering a backend that's clearly down/hung (which, for an overnight
        oneshot, otherwise grinds past its systemd ``TimeoutStartSec``). A
        success resets the run. ``0`` disables the breaker. Default 5.
    max_total_seconds:
        Wall-clock budget for the whole batch. The consecutive-failure breaker
        only catches a *hard-down* backend — an alive-but-slow or flapping one
        (where lone successes keep resetting the counter) can still grind a
        large batch past the caller's systemd ``TimeoutStartSec`` and get
        SIGTERMed with *zero* output. Once the cumulative elapsed time reaches
        this budget, stop starting new items and return the rest as ``aborted``
        results (one per item, nothing dropped) so the caller can still write a
        complete, partial-but-honest result set. Set it comfortably below the
        unit's ``TimeoutStartSec`` (leave margin for one in-flight call's read
        timeout). ``None`` (default) disables the budget. See OPS_TICKET #2772.
    max_retries_on_timeout:
        How many times to retry a single item on ``OllamaReadTimeoutError``
        before marking it aborted. A read timeout means the server is alive but
        temporarily slow (model loading, GPU/CPU contention) — a single retry
        usually succeeds. Defaults to 1. Set to 0 to disable retries (legacy
        behaviour). The circuit breaker is NOT incremented on a timeout that
        succeeds after a retry; it IS incremented if all retry attempts fail.
        See OPS_TICKET #2908.
    max_tokens, temperature, system:
        Passed through to ``messages.create``.
    client:
        Optional pre-constructed LLM client. If ``None``,
        ``get_llm_client()`` is invoked — useful for dependency injection
        in tests.
    now:
        Monotonic clock used for the wall-clock budget and per-item timing.
        Injectable so tests can drive the budget deterministically; defaults
        to ``time.monotonic``.

    Returns
    -------
    List of :class:`BatchResult`, one per input item, preserving order.
    """
    if max_concurrency != 1:
        logger.warning(
            "run_batch: max_concurrency=%d requested but serial loop is the only path",
            max_concurrency,
        )

    if client is None:
        from sibyl.llm.factory import get_llm_client

        client = get_llm_client()

    results: list[BatchResult] = []
    items_list = list(items)
    total = len(items_list)

    # Pre-flight: if the client supports it, check Ollama reachability and
    # model availability in one short round-trip so a dead or misconfigured
    # backend aborts the whole batch immediately.  Without this the circuit
    # breaker needs 5 × connect_timeout before tripping, and the log message
    # ("LLM backend error for item N/N") doesn't distinguish "server is down"
    # from "model not pulled" (OPS_TICKET #2844).
    #
    # #1851 panel round: the batch aborts ONLY on a STRUCTURED conclusive
    # verdict — a result whose ``reason`` is ``backend_down`` (connection
    # refused) or ``model_missing`` (confirmed absent tag). Anything else —
    # ``None``, a legacy string, an auto-speccing mock's truthy return, or the
    # pre-flight call itself raising (wrong signature, weird client) — is
    # inconclusive: warn and proceed; the circuit breaker + time budget own
    # slowness. No substring matching on messages, ever.
    check = getattr(client, "check_available", None)
    if callable(check):
        preflight: Any = None
        try:
            preflight = check(model=model)
        except Exception as exc:  # noqa: BLE001 — a raising pre-flight must never crash the batch
            logger.warning(
                "run_batch: pre-flight check itself raised (%s: %s) — proceeding",
                type(exc).__name__,
                exc,
            )
            preflight = None
        reason = getattr(preflight, "reason", None)
        if reason in ("backend_down", "model_missing"):
            message = getattr(preflight, "message", str(preflight))
            logger.error("run_batch: Ollama pre-flight failed (%s) — %s", reason, message)
            abort_msg = f"preflight: {message}"
            return [
                BatchResult(
                    item=item,
                    raw="",
                    parsed=None,
                    error=abort_msg,
                    extra={"aborted": True, "aborted_reason": reason},
                )
                for item in items_list
            ]
        if preflight is not None:
            logger.warning(
                "run_batch: pre-flight returned an unstructured result (%r) — "
                "inconclusive, proceeding",
                preflight,
            )

    consecutive_failures = 0
    batch_started = now()
    for idx, item in enumerate(items_list, start=1):
        # Circuit breaker: a down/hung backend fails every call, so once we've
        # seen enough in a row, stop and mark the rest aborted rather than
        # grind the whole batch against a dead server (one result per item is
        # preserved — nothing is silently dropped).
        if max_consecutive_failures and consecutive_failures >= max_consecutive_failures:
            remaining = items_list[idx - 1 :]
            logger.warning(
                "run_batch: backend appears down (%d consecutive failures); "
                "aborting remaining %d/%d item(s)",
                consecutive_failures,
                len(remaining),
                total,
            )
            abort_msg = (
                f"aborted: backend unavailable after {consecutive_failures} consecutive failures"
            )
            for skipped in remaining:
                results.append(
                    BatchResult(
                        item=skipped,
                        raw="",
                        parsed=None,
                        error=abort_msg,
                        extra={"aborted": True, "aborted_reason": "backend_down"},
                    )
                )
            break

        # Wall-clock budget: the consecutive-failure breaker above only trips on
        # a *hard-down* backend. An alive-but-slow/flapping one (lone successes
        # keep resetting the counter) can still grind past the caller's systemd
        # TimeoutStartSec and get SIGTERMed with ZERO output. Stop cleanly once
        # the cumulative budget is spent and mark the rest aborted so the caller
        # still returns a full, writable result set. See OPS_TICKET #2772.
        if max_total_seconds is not None and (now() - batch_started) >= max_total_seconds:
            remaining = items_list[idx - 1 :]
            elapsed_total = now() - batch_started
            logger.warning(
                "run_batch: time budget of %.0fs exceeded (%.0fs elapsed); "
                "aborting remaining %d/%d item(s)",
                max_total_seconds,
                elapsed_total,
                len(remaining),
                total,
            )
            abort_msg = f"aborted: batch time budget of {max_total_seconds:.0f}s exceeded"
            for skipped in remaining:
                results.append(
                    BatchResult(
                        item=skipped,
                        raw="",
                        parsed=None,
                        error=abort_msg,
                        extra={"aborted": True, "aborted_reason": "time_budget"},
                    )
                )
            break

        try:
            prompt = _format_prompt(prompt_template, item)
        except Exception as exc:  # pragma: no cover - trivial
            logger.exception("prompt render failed for item %d/%d", idx, total)
            results.append(
                BatchResult(item=item, raw="", parsed=None, error=f"prompt_render: {exc}")
            )
            continue

        started = now()
        # Read timeouts are transient (model warming up, brief GPU/CPU
        # contention) — retry once before marking the item aborted.
        # Connection errors and other LLMBackendErrors are NOT retried
        # because they indicate a hard-down or misconfigured backend.
        # (OPS_TICKET #2908)
        _call_ok = False
        _retry_budget = max_retries_on_timeout
        while not _call_ok:
            try:
                resp = client.messages.create(
                    model=model,
                    max_tokens=max_tokens,
                    messages=[{"role": "user", "content": prompt}],
                    temperature=temperature,
                    system=system,
                )
                _call_ok = True
            except _OllamaReadTimeoutError as exc:
                if _retry_budget > 0:
                    _retry_budget -= 1
                    logger.warning(
                        "LLM read timeout for item %d/%d (%.0fs elapsed); "
                        "retrying (%d attempt(s) remaining)",
                        idx,
                        total,
                        now() - started,
                        _retry_budget,
                    )
                else:
                    # Expected backend failure (down, timeout, model missing).
                    # Skip the full traceback to avoid polluting the journal
                    # with httpx internals the incident-digest misreads as an
                    # "Unhandled exception" (OPS_TICKET #2829).
                    elapsed = now() - started
                    consecutive_failures += 1
                    logger.error("LLM backend error for item %d/%d: %s", idx, total, exc)
                    results.append(
                        BatchResult(
                            item=item,
                            raw="",
                            parsed=None,
                            error=f"llm_call: {exc}",
                            elapsed_s=elapsed,
                        )
                    )
                    break
            except _LLMBackendError as exc:
                elapsed = now() - started
                consecutive_failures += 1
                logger.error("LLM backend error for item %d/%d: %s", idx, total, exc)
                results.append(
                    BatchResult(
                        item=item,
                        raw="",
                        parsed=None,
                        error=f"llm_call: {exc}",
                        elapsed_s=elapsed,
                    )
                )
                break
            except Exception as exc:
                elapsed = now() - started
                consecutive_failures += 1
                logger.exception("LLM call failed for item %d/%d", idx, total)
                results.append(
                    BatchResult(
                        item=item,
                        raw="",
                        parsed=None,
                        error=f"llm_call: {exc}",
                        elapsed_s=elapsed,
                    )
                )
                break
        if not _call_ok:
            continue

        consecutive_failures = 0
        elapsed = now() - started
        try:
            text = resp.content[0].text if resp.content else ""
        except (AttributeError, IndexError):
            text = ""
        parsed = _extract_json(text)
        coerced = _coerce_to_schema(parsed, schema)
        results.append(BatchResult(item=item, raw=text, parsed=coerced, elapsed_s=elapsed))
        logger.info(
            "batch item %d/%d done in %.1fs (parsed=%s)",
            idx,
            total,
            elapsed,
            coerced is not None,
        )

    return results

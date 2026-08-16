"""Tests for ``sibyl.llm.batch_jobs.llm_batch_runner.run_batch``."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from sibyl.llm.batch_jobs import BatchResult, run_batch
from sibyl.llm.local_client import OllamaError


@dataclass
class _FakeTextBlock:
    text: str
    type: str = "text"


@dataclass
class _FakeResponse:
    content: list[_FakeTextBlock]


@dataclass
class _FakeMessagesProxy:
    scripted: list[str]
    calls: list[dict[str, Any]] = field(default_factory=list)

    def create(self, **kwargs: Any) -> _FakeResponse:
        self.calls.append(kwargs)
        idx = len(self.calls) - 1
        text = self.scripted[idx] if idx < len(self.scripted) else ""
        return _FakeResponse(content=[_FakeTextBlock(text=text)])


class _FakeClient:
    def __init__(self, scripted: list[str]) -> None:
        self.messages = _FakeMessagesProxy(scripted=scripted)


def test_run_batch_happy_path_parses_json() -> None:
    scripted = [
        '{"service": "sibyl-a", "anomaly_score": 10, "summary": "ok", "action_recommended": "none"}',
        '```json\n{"service": "sibyl-b", "anomaly_score": 80, "summary": "errors", "action_recommended": "page"}\n```',
    ]
    client = _FakeClient(scripted)
    items = [{"svc": "sibyl-a", "chunk": "foo"}, {"svc": "sibyl-b", "chunk": "bar"}]
    results = run_batch(
        items=items,
        prompt_template="svc={svc} chunk={chunk}",
        schema={"service": str, "anomaly_score": int, "summary": str, "action_recommended": str},
        client=client,
    )
    assert len(results) == 2
    assert all(isinstance(r, BatchResult) for r in results)
    assert results[0].parsed == {
        "service": "sibyl-a",
        "anomaly_score": 10,
        "summary": "ok",
        "action_recommended": "none",
    }
    assert results[1].parsed["anomaly_score"] == 80
    # Prompt template was rendered per item
    assert "svc=sibyl-a" in client.messages.calls[0]["messages"][0]["content"]


def test_run_batch_malformed_json_yields_none_parsed() -> None:
    client = _FakeClient(["I could not answer as JSON, sorry."])
    items = [{"x": 1}]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        schema={"decision_quality": int, "rationale": str},
        client=client,
    )
    assert len(results) == 1
    assert results[0].parsed is None
    assert "could not" in results[0].raw.lower()


def test_run_batch_extracts_json_from_prose() -> None:
    # Model puts a JSON object inside a wall of prose.
    response = (
        "Sure, here is my analysis:\n\n"
        'The result is {"event_ticker": "KXFOO", "resolution_criteria": "flip a coin", '
        '"settlement_source": "NIST"}.\n\nHope this helps!'
    )
    client = _FakeClient([response])
    items = [{"ticker": "KXFOO"}]
    results = run_batch(
        items=items,
        prompt_template="ticker={ticker}",
        client=client,
    )
    assert results[0].parsed is not None
    assert results[0].parsed["event_ticker"] == "KXFOO"


def test_run_batch_callable_prompt_template() -> None:
    client = _FakeClient(['{"ok": 1}'])
    calls: list[str] = []

    def render(item: Any) -> str:
        calls.append(f"rendered:{item['n']}")
        return calls[-1]

    results = run_batch(items=[{"n": 7}], prompt_template=render, client=client)
    assert len(results) == 1
    assert calls == ["rendered:7"]
    assert client.messages.calls[0]["messages"][0]["content"] == "rendered:7"


def test_run_batch_llm_exception_captured() -> None:
    class _BoomProxy:
        def create(self, **_kw: Any) -> Any:
            raise RuntimeError("ollama-down")

    class _BoomClient:
        messages = _BoomProxy()

    results = run_batch(
        items=[{"x": 1}],
        prompt_template="x={x}",
        client=_BoomClient(),
    )
    assert len(results) == 1
    assert results[0].parsed is None
    assert results[0].error and "ollama-down" in results[0].error


def test_run_batch_llm_backend_error_logs_error_not_exception(caplog: Any) -> None:
    # OPS_TICKET #2829: LLMBackendError (e.g. OllamaError) must be logged at
    # ERROR level WITHOUT a traceback so the incident digest does not mislabel
    # it "Unhandled exception: sibyl.llm.local_client.OllamaError".
    class _OllamaDownProxy:
        def create(self, **_kw: Any) -> Any:
            raise OllamaError("Ollama connection refused at http://localhost:11434")

    class _OllamaDownClient:
        messages = _OllamaDownProxy()

    with caplog.at_level(logging.ERROR, logger="sibyl.llm.batch_jobs.llm_batch_runner"):
        results = run_batch(
            items=[{"x": 1}],
            prompt_template="x={x}",
            client=_OllamaDownClient(),
        )

    assert len(results) == 1
    assert results[0].parsed is None
    assert results[0].error and "Ollama connection refused" in results[0].error
    # The log record must exist at ERROR level…
    backend_records = [r for r in caplog.records if "backend error" in r.message]
    assert backend_records, "expected 'LLM backend error' log record"
    # …but must NOT carry an exception traceback (exc_info=None means no traceback).
    assert all(r.exc_info is None for r in backend_records), (
        "LLMBackendError must NOT be logged with exc_info (traceback noise "
        "in journal causes misleading incident-digest label)"
    )


def test_run_batch_unexpected_exception_still_logs_traceback(caplog: Any) -> None:
    # Unexpected errors (not LLMBackendError) must still produce a full traceback
    # in the journal so engineers can diagnose code bugs.
    class _BugProxy:
        def create(self, **_kw: Any) -> Any:
            raise AttributeError("unexpected bug in client")

    class _BugClient:
        messages = _BugProxy()

    with caplog.at_level(logging.ERROR, logger="sibyl.llm.batch_jobs.llm_batch_runner"):
        results = run_batch(
            items=[{"x": 1}],
            prompt_template="x={x}",
            client=_BugClient(),
        )

    assert results[0].parsed is None
    assert results[0].error and "unexpected bug" in results[0].error
    # logger.exception stores exc_info on the record.
    exc_records = [r for r in caplog.records if r.exc_info is not None]
    assert exc_records, "unexpected exceptions must be logged with traceback"


def test_run_batch_coerces_schema_types() -> None:
    client = _FakeClient(['{"anomaly_score": "45", "summary": 42}'])
    results = run_batch(
        items=[{"svc": "x"}],
        prompt_template="svc={svc}",
        schema={"anomaly_score": int, "summary": str},
        client=client,
    )
    assert results[0].parsed is not None
    assert results[0].parsed["anomaly_score"] == 45  # cast str→int
    assert results[0].parsed["summary"] == "42"  # cast int→str


def test_run_batch_non_mapping_item() -> None:
    client = _FakeClient(['{"ok": 1}'])
    results = run_batch(
        items=["hello"],
        prompt_template="got {item}",
        client=client,
    )
    assert len(results) == 1
    assert client.messages.calls[0]["messages"][0]["content"] == "got hello"


def test_run_batch_empty_items() -> None:
    client = _FakeClient([])
    results = run_batch(items=[], prompt_template="{x}", client=client)
    assert results == []
    assert client.messages.calls == []


@dataclass
class _CountingBoomProxy:
    """messages proxy that raises on every call and counts attempts."""

    calls: int = 0

    def create(self, **_kw: Any) -> Any:
        self.calls += 1
        raise RuntimeError("ollama-down")


class _CountingBoomClient:
    def __init__(self) -> None:
        self.messages = _CountingBoomProxy()


def test_run_batch_circuit_breaker_trips_after_consecutive_failures() -> None:
    # A backend that's hard-down must not make us grind the whole batch — the
    # overnight oneshot would otherwise hit its systemd TimeoutStartSec.
    client = _CountingBoomClient()
    items = [{"x": i} for i in range(20)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_consecutive_failures=3,
    )
    # One result per input item — nothing silently dropped.
    assert len(results) == 20
    # Only 3 LLM calls were attempted before the breaker tripped.
    assert client.messages.calls == 3
    # First 3 carry the real call error; the remainder are flagged aborted.
    assert all(r.error and "ollama-down" in r.error for r in results[:3])
    assert all(r.extra.get("aborted") for r in results[3:])
    assert all(r.error and "aborted" in r.error for r in results[3:])
    assert all(r.parsed is None for r in results)


def test_run_batch_circuit_breaker_resets_on_success() -> None:
    # fail, fail, success, fail, fail — never 3 in a row, so it must not trip.
    class _FlakyProxy:
        def __init__(self) -> None:
            self.calls = 0

        def create(self, **_kw: Any) -> Any:
            self.calls += 1
            if self.calls == 3:
                return _FakeResponse(content=[_FakeTextBlock(text='{"ok": 1}')])
            raise RuntimeError("flaky")

    class _FlakyClient:
        def __init__(self) -> None:
            self.messages = _FlakyProxy()

    client = _FlakyClient()
    items = [{"x": i} for i in range(5)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_consecutive_failures=3,
    )
    # All five attempted — the success at call 3 reset the counter.
    assert client.messages.calls == 5
    assert len(results) == 5
    assert not any(r.extra.get("aborted") for r in results)


def test_run_batch_circuit_breaker_disabled_processes_all() -> None:
    # max_consecutive_failures=0 preserves the legacy "grind through" behavior.
    client = _CountingBoomClient()
    items = [{"x": i} for i in range(10)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_consecutive_failures=0,
    )
    assert client.messages.calls == 10
    assert len(results) == 10
    assert not any(r.extra.get("aborted") for r in results)


def test_run_batch_circuit_breaker_abort_tagged_backend_down() -> None:
    # Circuit-breaker aborts must be distinguishable from time-budget aborts so a
    # reader can tell "backend dead" from "healthy but slow".
    client = _CountingBoomClient()
    items = [{"x": i} for i in range(6)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_consecutive_failures=2,
    )
    aborted = [r for r in results if r.extra.get("aborted")]
    assert aborted  # at least one item was aborted after the breaker tripped
    assert all(r.extra.get("aborted_reason") == "backend_down" for r in aborted)


class _ClockedClient:
    """Fake client whose every ``create()`` advances a shared monotonic clock.

    Lets tests drive ``run_batch``'s wall-clock budget deterministically without
    real sleeps: pass ``now=client.now`` and the clock only moves as items are
    processed.
    """

    def __init__(self, step: float, text: str = '{"ok": 1}') -> None:
        self.t = 0.0
        self.step = step
        self.calls = 0
        outer = self

        class _Proxy:
            def create(self, **_kw: Any) -> _FakeResponse:
                outer.calls += 1
                outer.t += outer.step
                return _FakeResponse(content=[_FakeTextBlock(text=text)])

        self.messages = _Proxy()

    def now(self) -> float:
        return self.t


def test_run_batch_time_budget_aborts_remaining() -> None:
    # An alive-but-slow backend never trips the consecutive-failure breaker (each
    # call succeeds), so only the wall-clock budget can stop the grind before the
    # caller's systemd TimeoutStartSec.
    client = _ClockedClient(step=100.0)
    items = [{"x": i} for i in range(10)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_total_seconds=250.0,
        now=client.now,
    )
    # One result per input item — nothing silently dropped.
    assert len(results) == 10
    # 3 calls at 100s each -> clock reaches 300 >= 250 before item 4 starts.
    assert client.calls == 3
    assert all(not r.extra.get("aborted") for r in results[:3])
    assert all(r.parsed == {"ok": 1} for r in results[:3])
    # The remainder is flagged aborted with a time-budget reason, distinct from
    # the backend-down circuit breaker.
    assert all(r.extra.get("aborted") for r in results[3:])
    assert all(r.extra.get("aborted_reason") == "time_budget" for r in results[3:])
    assert all(r.error and "time budget" in r.error for r in results[3:])
    assert all(r.parsed is None for r in results[3:])


def test_run_batch_time_budget_none_processes_all() -> None:
    # Budget disabled (default) — even a slow clock processes every item.
    client = _ClockedClient(step=10_000.0)
    items = [{"x": i} for i in range(4)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_total_seconds=None,
        now=client.now,
    )
    assert client.calls == 4
    assert len(results) == 4
    assert not any(r.extra.get("aborted") for r in results)


def test_run_batch_time_budget_generous_processes_all() -> None:
    # A budget larger than the whole run is a no-op.
    client = _ClockedClient(step=10.0)
    items = [{"x": i} for i in range(5)]
    results = run_batch(
        items=items,
        prompt_template="x={x}",
        client=client,
        max_total_seconds=10_000.0,
        now=client.now,
    )
    assert client.calls == 5
    assert not any(r.extra.get("aborted") for r in results)


# ---------------------------------------------------------------------------
# Pre-flight check (OPS_TICKET #2844)
# ---------------------------------------------------------------------------


class _PrefightFailClient:
    """Client whose check_available returns an error — no LLM calls made."""

    def __init__(self, error: str) -> None:
        self._error = error

        class _Proxy:
            def create(self, **_kw: Any) -> Any:
                raise AssertionError("messages.create must not be called after preflight failure")

        self.messages = _Proxy()

    def check_available(self, model: Any = None) -> str:
        return self._error


class _PrefightOkClient:
    """Client whose check_available returns None (OK), then answers normally."""

    def __init__(self, responses: list[str]) -> None:
        self._inner = _FakeClient(responses)
        self.messages = self._inner.messages

    def check_available(self, model: Any = None) -> None:
        return None


def test_run_batch_preflight_backend_down_aborts_all_items() -> None:
    # A backend-down pre-flight failure must abort every item immediately without
    # attempting any LLM call (OPS_TICKET #2844: no 5 × connect_timeout overhead).
    client = _PrefightFailClient(
        "Ollama not reachable at http://localhost:11434 (connection refused)"
    )
    items = [{"x": i} for i in range(5)]
    results = run_batch(items=items, prompt_template="x={x}", client=client)
    assert len(results) == 5
    assert all(r.extra.get("aborted") for r in results)
    assert all(r.extra.get("aborted_reason") == "backend_down" for r in results)
    assert all("preflight" in (r.error or "") for r in results)
    assert all(r.parsed is None for r in results)


def test_run_batch_preflight_model_missing_uses_model_missing_reason() -> None:
    # A "model not available" pre-flight error must use the model_missing reason so
    # the run-level summary distinguishes it from a full server outage.
    client = _PrefightFailClient(
        "model 'llama3.1:8b' not available in Ollama (run: ollama pull llama3.1:8b)"
    )
    items = [{"x": 1}]
    results = run_batch(items=items, prompt_template="x={x}", client=client)
    assert len(results) == 1
    assert results[0].extra.get("aborted_reason") == "model_missing"
    assert results[0].extra.get("aborted") is True


def test_run_batch_preflight_ok_continues_normally() -> None:
    # A pre-flight that returns None must not interfere with normal batch execution.
    client = _PrefightOkClient(['{"ok": 1}', '{"ok": 2}'])
    items = [{"x": 1}, {"x": 2}]
    results = run_batch(items=items, prompt_template="x={x}", client=client)
    assert len(results) == 2
    assert not any(r.extra.get("aborted") for r in results)
    assert all(r.parsed is not None for r in results)


def test_run_batch_preflight_absent_client_still_works() -> None:
    # Clients without check_available (e.g. Claude CLI) skip the pre-flight silently.
    client = _FakeClient(['{"ok": 1}'])
    assert not hasattr(client, "check_available")
    results = run_batch(items=[{"x": 1}], prompt_template="x={x}", client=client)
    assert len(results) == 1
    assert results[0].parsed == {"ok": 1}

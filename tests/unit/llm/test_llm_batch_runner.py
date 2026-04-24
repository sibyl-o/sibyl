"""Tests for ``sibyl.llm.batch_jobs.llm_batch_runner.run_batch``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from sibyl.llm.batch_jobs import BatchResult, run_batch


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

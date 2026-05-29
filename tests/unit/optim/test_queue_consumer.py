"""Unit tests for the PROMPT_OPTIMIZE queue consumer (fake queue + fake runner)."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

from sibyl.optim.queue_consumer import (
    KIND,
    claim_and_run,
    enqueue_optimization,
    run_consumer,
)


@dataclass
class _Ticket:
    ticket_id: int
    kind: str
    payload: dict[str, Any]


@dataclass
class _FakeQueue:
    """Minimal in-memory ResearchQueue stand-in."""

    _queued: list[_Ticket] = field(default_factory=list)
    completed: list[tuple[int, dict, str | None]] = field(default_factory=list)
    failed: list[tuple[int, str, bool]] = field(default_factory=list)
    _next_id: int = 1

    def enqueue(self, kind, payload, *, priority=5, caused_by_lesson_id=None):
        t = _Ticket(self._next_id, kind, payload)
        self._next_id += 1
        self._queued.append(t)
        return t.ticket_id

    def claim_next(self, kinds, *, worker_id=None):
        for i, t in enumerate(self._queued):
            if t.kind in kinds:
                return self._queued.pop(i)
        return None

    def complete(self, ticket_id, outcome, *, evidence_uri=None):
        self.completed.append((ticket_id, outcome, evidence_uri))

    def fail(self, ticket_id, error_message, *, retry=False):
        self.failed.append((ticket_id, error_message, retry))


def _fake_result(*, run_id="run-1", pr_url="https://pr/1", passed=True):
    return SimpleNamespace(
        run=SimpleNamespace(run_id=run_id),
        baseline_reward=0.10,
        holdout_reward=0.13,
        gate_report=SimpleNamespace(passed=passed, first_failure=None if passed else "fitness"),
        pr_url=pr_url if passed else None,
    )


def test_enqueue_optimization():
    q = _FakeQueue()
    tid = enqueue_optimization(q, "equities_analysis_prompts", max_generations=3, open_pr=False)
    assert tid == 1
    assert q._queued[0].kind == KIND
    assert q._queued[0].payload == {
        "artifact_key": "equities_analysis_prompts",
        "max_generations": 3,
        "open_pr": False,
    }


def test_claim_and_run_success_completes_ticket():
    q = _FakeQueue()
    enqueue_optimization(q, "equities_analysis_prompts")
    captured = {}

    def fake_run(*, artifact_key, repo_dir, payload, today):
        captured["artifact_key"] = artifact_key
        captured["payload"] = payload
        return _fake_result()

    out = claim_and_run(q, repo_dir="/repo", run_fn=fake_run)
    assert out is not None
    assert out["gate_passed"] is True
    assert out["pr_url"] == "https://pr/1"
    assert out["run_id"] == "run-1"
    assert captured["artifact_key"] == "equities_analysis_prompts"
    # Ticket completed with the outcome + evidence uri.
    assert q.completed and q.completed[0][0] == 1
    assert q.completed[0][2] == "https://pr/1"
    assert not q.failed


def test_claim_and_run_no_ticket_returns_none():
    q = _FakeQueue()
    assert claim_and_run(q, repo_dir="/repo", run_fn=lambda **k: _fake_result()) is None


def test_claim_and_run_missing_artifact_key_fails_ticket():
    q = _FakeQueue()
    q.enqueue(KIND, {})  # no artifact_key

    def fake_run(**kwargs):
        raise AssertionError("run_fn must not be called without artifact_key")

    out = claim_and_run(q, repo_dir="/repo", run_fn=fake_run)
    assert out is not None and "error" in out
    assert q.failed and q.failed[0][0] == 1
    assert q.failed[0][2] is False  # no retry
    assert not q.completed


def test_claim_and_run_runner_exception_fails_ticket():
    q = _FakeQueue()
    enqueue_optimization(q, "equities_analysis_prompts")

    def boom(**kwargs):
        raise RuntimeError("eval panel not found")

    out = claim_and_run(q, repo_dir="/repo", run_fn=boom)
    assert out["error"] == "eval panel not found"
    assert q.failed and not q.completed


def test_run_consumer_drains_up_to_max():
    q = _FakeQueue()
    for _ in range(3):
        enqueue_optimization(q, "equities_analysis_prompts")
    outs = run_consumer(q, repo_dir="/repo", max_tickets=2, run_fn=lambda **k: _fake_result())
    assert len(outs) == 2
    assert len(q._queued) == 1  # one left
    assert len(q.completed) == 2


def test_run_consumer_stops_when_empty():
    q = _FakeQueue()
    enqueue_optimization(q, "equities_analysis_prompts")
    outs = run_consumer(q, repo_dir="/repo", max_tickets=5, run_fn=lambda **k: _fake_result())
    assert len(outs) == 1  # only one ticket, stops early

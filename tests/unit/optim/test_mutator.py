"""Unit tests for the ReflectiveMutator (offline — injected llm_fn)."""

from __future__ import annotations

from sibyl.optim.candidate import Trace
from sibyl.optim.mutator import ReflectiveMutator


def test_parses_and_preserves_omitted_symbols():
    current = {"A": "old a", "B": "old b"}
    m = ReflectiveMutator(llm_fn=lambda s, u, t: '{"A": "new a"}')  # omits B
    out = m.propose(current, [], n=1)
    assert len(out) == 1
    assert out[0]["A"] == "new a"
    assert out[0]["B"] == "old b"  # omitted → current preserved


def test_variant_identical_to_current_is_skipped():
    m = ReflectiveMutator(llm_fn=lambda s, u, t: '{"A": "x"}')
    assert m.propose({"A": "x"}, [], n=3) == []


def test_identical_variants_are_deduped():
    m = ReflectiveMutator(llm_fn=lambda s, u, t: '{"A": "y"}')
    out = m.propose({"A": "x"}, [], n=3)
    assert len(out) == 1


def test_malformed_json_skipped():
    m = ReflectiveMutator(llm_fn=lambda s, u, t: "this is not json")
    assert m.propose({"A": "x"}, [], n=2) == []


def test_llm_exception_does_not_abort():
    def boom(s, u, t):
        raise RuntimeError("provider down")

    m = ReflectiveMutator(llm_fn=boom)
    assert m.propose({"A": "x"}, [], n=2) == []


def test_strips_code_fences():
    m = ReflectiveMutator(llm_fn=lambda s, u, t: '```json\n{"A": "fenced"}\n```')
    out = m.propose({"A": "old"}, [], n=1)
    assert out and out[0]["A"] == "fenced"


def test_system_prompt_temperature_and_failure_digest_passed():
    calls: list[tuple[str, str, float]] = []

    def fake(system, user, temp):
        calls.append((system, user, temp))
        return '{"A": "improved"}'

    m = ReflectiveMutator(llm_fn=fake, temperature=0.7)
    traces = [Trace("item7", ok=False, score=-0.12, detail={"err": "out_of_range"})]
    m.propose({"A": "old text"}, traces, n=1)

    assert calls, "llm_fn must be invoked"
    system, user, temp = calls[0]
    assert temp == 0.7  # temperature > 0 for diversity
    assert "JSON" in system  # strict-output instruction
    assert "old text" in user  # current constants included
    assert "item7" in user  # failure digest item
    assert "out_of_range" in user  # failure detail surfaced for reflection
    assert "INVALID-OUTPUT" in user  # ok=False rendered


def test_n_independent_calls_for_diversity():
    n_calls = {"count": 0}

    def fake(s, u, t):
        n_calls["count"] += 1
        return f'{{"A": "variant {n_calls["count"]}"}}'

    m = ReflectiveMutator(llm_fn=fake)
    out = m.propose({"A": "old"}, [], n=3)
    assert n_calls["count"] == 3
    assert len(out) == 3  # all distinct

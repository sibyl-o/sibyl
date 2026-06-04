"""Tests for the shared ADR-005 §5 precondition gate."""

from __future__ import annotations

import json

from sibyl.learning.adr005_gate import count_dl_experts, evaluate_adr005_preconditions


def test_holds_with_zero_dl_experts() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 0, settlement_stats_fn=lambda: (500, 5)
    )
    assert r.passed is False
    assert r.reason == "insufficient_dl_experts"


def test_holds_with_thin_settlement() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 5, settlement_stats_fn=lambda: (50, 1)
    )
    assert r.passed is False
    assert r.reason == "insufficient_settlement_signal"


def test_passes_when_both_met() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 5, settlement_stats_fn=lambda: (100, 3)
    )
    assert r.passed is True
    assert r.reason is None


def test_default_fns_are_fail_closed() -> None:
    # No registry / no settlement query → (0, 0) → holds.
    r = evaluate_adr005_preconditions()
    assert r.passed is False


def test_count_dl_experts(tmp_path, monkeypatch) -> None:
    # Pin the JSON backend so the test is hermetic regardless of an ambient
    # SIBYL_REGISTRY_BACKEND=pg (ADR-011 makes PG the gmk source of truth);
    # count_dl_experts honors that env var, so without this it would read PG.
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    p = tmp_path / "registry.json"
    p.write_text(json.dumps({"a": {"tags": ["dl_expert"]}, "b": {"tags": []}}))
    assert count_dl_experts(p) == 1
    assert count_dl_experts(tmp_path / "missing.json") == 0

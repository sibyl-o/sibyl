"""Tests for the shared ADR-005 §5 precondition gate."""

from __future__ import annotations

import json

from sibyl.learning.adr005_gate import (
    count_dl_experts,
    evaluate_adr005_preconditions,
    settlement_stats_from_events,
)


class _FakeCursor:
    def __init__(self, row):
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a, **k):
        pass

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, row):
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def cursor(self):
        return _FakeCursor(self._row)


class _FakeDB:
    def __init__(self, row):
        self._row = row

    def get_connection(self):
        return _FakeConn(self._row)


def _patch_db(monkeypatch, row_or_exc):
    import sibyl.db

    def _get_db():
        if isinstance(row_or_exc, Exception):
            raise row_or_exc
        return _FakeDB(row_or_exc)

    monkeypatch.setattr(sibyl.db, "get_db", _get_db)


def test_holds_with_zero_dl_experts() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 0, settlement_stats_fn=lambda: (500, 5)
    )
    assert r.passed is False
    assert r.reason == "insufficient_dl_experts"


# A passing diversity stub so the count/settlement tests below isolate THEIR
# precondition (the v1.2 diversity precondition is covered in test_adr005_diversity.py;
# without this the fail-closed default diversity check would mask the count/settlement
# reasons these tests assert).
def _diverse() -> tuple[bool, float | None, int]:
    return (True, 0.4, 5)


def test_holds_with_thin_settlement() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 5, settlement_stats_fn=lambda: (50, 1), diversity_fn=_diverse
    )
    assert r.passed is False
    assert r.reason == "insufficient_settlement_signal"


def test_passes_when_all_met() -> None:
    r = evaluate_adr005_preconditions(
        dl_expert_count_fn=lambda: 5, settlement_stats_fn=lambda: (100, 3), diversity_fn=_diverse
    )
    assert r.passed is True
    assert r.reason is None


def test_settlement_stats_fail_closed_on_no_db(monkeypatch) -> None:
    _patch_db(monkeypatch, RuntimeError("no db"))
    assert settlement_stats_from_events() == (0, 0)


def test_settlement_stats_reads_events(monkeypatch) -> None:
    _patch_db(monkeypatch, (275, 5))
    assert settlement_stats_from_events() == (275, 5)


def test_settlement_stats_none_row_is_zero(monkeypatch) -> None:
    _patch_db(monkeypatch, None)
    assert settlement_stats_from_events() == (0, 0)


def test_default_settlement_uses_events_query(monkeypatch) -> None:
    # The default settlement_stats_fn now reads sibyl_events (the #1 wiring fix):
    # with the real 275/5 signal and 5 experts, the precondition PASSES.
    _patch_db(monkeypatch, (275, 5))
    r = evaluate_adr005_preconditions(dl_expert_count_fn=lambda: 5, diversity_fn=_diverse)
    assert r.passed is True
    assert r.reason is None


def test_default_settlement_still_fail_closed_without_db(monkeypatch) -> None:
    # No DB → settlement reads (0, 0) → holds, even with enough experts.
    _patch_db(monkeypatch, RuntimeError("no db"))
    r = evaluate_adr005_preconditions(dl_expert_count_fn=lambda: 5, diversity_fn=_diverse)
    assert r.passed is False
    assert r.reason == "insufficient_settlement_signal"


def test_count_dl_experts(tmp_path, monkeypatch) -> None:
    # Pin the JSON backend so the test is hermetic regardless of an ambient
    # SIBYL_REGISTRY_BACKEND=pg (ADR-011 makes PG the gmk source of truth);
    # count_dl_experts honors that env var, so without this it would read PG.
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    p = tmp_path / "registry.json"
    p.write_text(json.dumps({"a": {"tags": ["dl_expert"]}, "b": {"tags": []}}))
    assert count_dl_experts(p) == 1
    assert count_dl_experts(tmp_path / "missing.json") == 0

"""Daily-rollover heartbeat for positions-reconcile (flywheel audit #7).

Clean reconcile cycles (~137/day) were one lesson each, drowning the weekly
synthesizer's window. They now roll up into ONE aggregate lesson per day;
breach/error cycles still write a verbatim lesson every time.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


reconcile = _load("positions_reconcile")


@pytest.fixture
def state_file(tmp_path, monkeypatch):
    p = tmp_path / "reconcile_heartbeat.json"
    monkeypatch.setattr(reconcile, "_HEARTBEAT_STATE", p)
    return p


@pytest.fixture
def captured_lessons(monkeypatch):
    """Capture LessonsStore().write calls without touching PG."""
    calls: list[dict] = []

    class _FakeStore:
        def write(self, **kwargs):
            calls.append(kwargs)
            return len(calls)

    monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", _FakeStore)
    return calls


def _clean() -> tuple[dict, dict]:
    return ({"total_rows_seen": 16, "total_errors": 0}, {"n_breaches": 0})


def _breach() -> tuple[dict, dict]:
    return ({"total_rows_seen": 16, "total_errors": 0}, {"n_breaches": 2})


class TestCleanHeartbeatRollup:
    def test_first_clean_cycle_writes_no_lesson(self, state_file, captured_lessons):
        summary, drift = _clean()
        assert reconcile._write_outcome_lesson(summary, drift) is None
        assert captured_lessons == []  # no per-cycle lesson
        # State seeded at 1 clean cycle today.
        st = json.loads(state_file.read_text())
        assert st["clean_cycles"] == 1

    def test_same_day_cycles_accumulate_without_lessons(self, state_file, captured_lessons):
        summary, drift = _clean()
        for _ in range(5):
            reconcile._write_outcome_lesson(summary, drift)
        assert captured_lessons == []  # 5 clean cycles, ZERO lessons
        assert json.loads(state_file.read_text())["clean_cycles"] == 5

    def test_day_rollover_flushes_one_aggregate_lesson(self, state_file, captured_lessons):
        # Seed yesterday with 137 accumulated clean cycles.
        state_file.write_text(json.dumps({"date": "2026-06-09", "clean_cycles": 137}))
        summary, drift = _clean()
        lesson_id = reconcile._write_outcome_lesson(summary, drift)
        assert lesson_id is not None  # flushed the prior day
        assert len(captured_lessons) == 1
        rec = captured_lessons[0]
        assert rec["kind"] == "routine_outcome"
        assert rec["detail"]["aggregated"] is True
        assert rec["detail"]["n_clean_cycles"] == 137
        assert rec["detail"]["date"] == "2026-06-09"
        # State reset to today @ 1.
        assert json.loads(state_file.read_text())["clean_cycles"] == 1

    def test_corrupt_state_treated_as_fresh(self, state_file, captured_lessons):
        state_file.write_text("{not json")
        assert reconcile._write_outcome_lesson(*_clean()) is None
        assert captured_lessons == []
        assert json.loads(state_file.read_text())["clean_cycles"] == 1


class TestBreachStillVerbatim:
    def test_breach_writes_lesson_every_time(self, state_file, captured_lessons):
        summary, drift = _breach()
        reconcile._write_outcome_lesson(summary, drift)
        reconcile._write_outcome_lesson(summary, drift)
        # Two breach cycles → two verbatim lessons (no rollup for signal).
        assert len(captured_lessons) == 2
        assert all(c["confidence"] == 0.6 for c in captured_lessons)
        assert all("drift breach" in c["summary"] for c in captured_lessons)

    def test_breach_does_not_touch_heartbeat_state(self, state_file, captured_lessons):
        reconcile._write_outcome_lesson(*_breach())
        assert not state_file.exists()  # breach path never writes the heartbeat file

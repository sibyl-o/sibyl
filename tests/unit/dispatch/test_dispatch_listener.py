"""Tests for ``scripts/dispatch_listener.py`` — the event-driven driver.

Covers the pure bits: the wake filter (only ``queued`` notifications wake
us) and the drain loop (until-empty, stop-on-requeue, runaway cap,
crash-tolerant). The LISTEN plumbing is the already-tested
``DispatchTasksListener``; the daemon loop itself isn't unit-tested.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def mod():
    sys.path.insert(0, str(_REPO_ROOT / "scripts"))
    try:
        if "dispatch_listener" in sys.modules:
            del sys.modules["dispatch_listener"]
        yield importlib.import_module("dispatch_listener")
    finally:
        sys.path.pop(0)


def _r(dispatch_id: int, status: str):
    return SimpleNamespace(dispatch_id=dispatch_id, status=status)


# ── _should_wake ──────────────────────────────────────────────────────


def test_wake_on_queued(mod) -> None:
    assert mod._should_wake({"status": "queued"}) is True


@pytest.mark.parametrize("status", ["claimed", "in_progress", "completed", "failed", None])
def test_no_wake_on_non_queued(mod, status) -> None:
    assert mod._should_wake({"status": status}) is False


# ── _drain ────────────────────────────────────────────────────────────


def test_drain_until_empty(mod) -> None:
    seq = iter([_r(1, "completed"), _r(2, "completed"), None])
    assert mod._drain(lambda: next(seq)) == 2


def test_drain_empty_immediately(mod) -> None:
    assert mod._drain(lambda: None) == 0


def test_drain_stops_on_retried(mod) -> None:
    # a rate-limited requeue → stop, don't hot-loop re-claiming it
    calls = {"n": 0}

    def run_once():
        calls["n"] += 1
        return _r(5, "retried")

    assert mod._drain(run_once) == 1
    assert calls["n"] == 1  # did NOT call again


def test_drain_runaway_capped(mod, monkeypatch) -> None:
    monkeypatch.setattr(mod, "MAX_DRAIN", 3)
    calls = {"n": 0}

    def run_once():
        calls["n"] += 1
        return _r(calls["n"], "completed")  # never returns None

    assert mod._drain(run_once) == 3  # capped


def test_drain_tolerates_run_once_raising(mod) -> None:
    def run_once():
        raise RuntimeError("boom")

    # must not propagate — the daemon survives, fallback poll retries
    assert mod._drain(run_once) == 0

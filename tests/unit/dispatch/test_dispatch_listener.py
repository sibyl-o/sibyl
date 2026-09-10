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


# ── the pre-migration startup probe (panel round 2, O6) ───────────────


def test_main_refuses_to_start_on_a_pre_migration_schema(mod, monkeypatch) -> None:
    """`main()` probes `safe_timestamptz` BEFORE anything can claim.

    This unit is `Restart=always` + `WantedBy=default.target`, so a reboot or
    a crash between `git pull` and `sibyl db migrate` re-execs the NEW code
    against the OLD schema and every claim raises 42883 — and a stamped-but-
    missing revision (S2) reaches the same state with migrations reporting
    success. Exit non-zero with ONE actionable line instead, and never open
    the LISTEN connection or drain.
    """
    monkeypatch.setenv("SIBYL_DISPATCH_WORKER", "1")
    import sibyl.dispatch.queue as queue_mod

    monkeypatch.setattr(queue_mod, "claim_schema_error", lambda: "safe_timestamptz(text) missing")

    def _never(*_a, **_k):
        raise AssertionError("the driver must not touch the queue before the probe passes")

    monkeypatch.setattr(mod, "_drain", _never)
    import sibyl.dispatch.notify_listener as nl

    monkeypatch.setattr(nl, "DispatchTasksListener", _never)

    rc = mod.main()
    assert rc == mod.EXIT_SCHEMA
    assert rc != 0 and rc != 3  # not "success", not "disabled"


def test_main_probes_after_the_opt_in_gate(mod, monkeypatch) -> None:
    """A unit that is simply switched off must not need a database at all —
    the probe runs after the SIBYL_DISPATCH_WORKER gate, not before it."""
    monkeypatch.delenv("SIBYL_DISPATCH_WORKER", raising=False)
    import sibyl.dispatch.queue as queue_mod

    def _never() -> str:
        raise AssertionError("disabled units must not probe the database")

    monkeypatch.setattr(queue_mod, "claim_schema_error", _never)
    assert mod.main() == 3

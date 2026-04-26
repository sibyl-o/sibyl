"""Tests for the architect/supervisor unification skip path.

When the architect daemon is currently writing a fresh heartbeat under
``data/``, the timer-driven ``sibyl supervisor watch`` invocation must
exit early as a no-op so we don't double-run the cycle.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.architect.heartbeat import write_heartbeat
from sibyl.cli.supervisor_cli import watch_impl


@pytest.fixture()
def chdir_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run watch_impl from a clean cwd so it reads the right ``data/`` dir."""
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SIBYL_SUPERVISOR_FORCE", raising=False)
    return tmp_path


def test_skips_when_architect_heartbeat_is_fresh(
    chdir_tmp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_heartbeat(chdir_tmp / "data", tick=42, interval_s=300.0)

    # If skip works, SupervisorWatcher.run_cycle() must NOT be called —
    # poison it so any invocation crashes the test loudly.
    def _boom(*_a: object, **_kw: object) -> None:
        raise AssertionError("watch_impl should have skipped, but ran the cycle")

    monkeypatch.setattr("sibyl.supervisor.watcher.SupervisorWatcher.run_cycle", _boom)
    # Should return cleanly (no exception, no run_cycle).
    watch_impl(dry_run=True)


def test_runs_cycle_when_no_heartbeat(chdir_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    called: dict[str, int] = {"n": 0}

    def _stub_run_cycle(self: object) -> dict[str, object]:
        called["n"] += 1
        return {
            "timestamp": "2026-04-26T00:00:00+00:00",
            "domains_scanned": [],
            "new_refits": [],
            "emergencies": [],
            "pending_refits": 0,
            "festina": {"enabled": False},
            "domain_metrics": {},
        }

    monkeypatch.setattr("sibyl.supervisor.watcher.SupervisorWatcher.run_cycle", _stub_run_cycle)
    watch_impl(dry_run=True)
    assert called["n"] == 1


def test_force_env_overrides_skip(chdir_tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_heartbeat(chdir_tmp / "data", tick=99, interval_s=300.0)
    monkeypatch.setenv("SIBYL_SUPERVISOR_FORCE", "1")

    called: dict[str, int] = {"n": 0}

    def _stub_run_cycle(self: object) -> dict[str, object]:
        called["n"] += 1
        return {
            "timestamp": "2026-04-26T00:00:00+00:00",
            "domains_scanned": [],
            "new_refits": [],
            "emergencies": [],
            "pending_refits": 0,
            "festina": {"enabled": False},
            "domain_metrics": {},
        }

    monkeypatch.setattr("sibyl.supervisor.watcher.SupervisorWatcher.run_cycle", _stub_run_cycle)
    watch_impl(dry_run=True)
    assert called["n"] == 1, "SIBYL_SUPERVISOR_FORCE=1 must bypass the skip"

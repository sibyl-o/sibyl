"""IBKR connectivity probe state machine (green/yellow/red) transitions.

Catches the 2026-05-13 outage class: IB Gateway clean-exited and stayed
dead, probe correctly went red, but operators relied on the dashboard
panel — which only renders the current state, not the *stage* (tcp vs
handshake vs accounts vs stale). Different stages require different
recoveries; conflating them leads to mass-restart cargo culting.

This test pins down the state-machine semantics:
  * green requires N consecutive successes (default 1)
  * yellow at ≥3 consecutive failures
  * red at ≥10 consecutive failures
  * the JSON state file always reflects the in-memory state
  * the `last_error` field captures the failing stage label so an
    operator can distinguish "tcp refused" (gateway dead) from
    "handshake timeout" (gateway alive but TWS API wedged) from
    "accounts empty" (paper login locked).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def probe_state_path(tmp_path: Path) -> Path:
    return tmp_path / "sibyl-ibkr-connectivity.json"


@pytest.fixture
def monitor(probe_state_path: Path):
    """Construct an IbkrConnectivityMonitor pointed at a tmp state path."""
    try:
        from sibyl.monitoring.ibkr_connectivity import IbkrConnectivityMonitor
    except ImportError as e:
        pytest.skip(f"ibkr_connectivity import failed: {e}")
    return IbkrConnectivityMonitor(
        host="127.0.0.1",
        port=4002,
        state_path=probe_state_path,
        # Constructor kwargs were renamed in IbkrConnectivityMonitor:
        #   yellow_at_consecutive_failures → warning_threshold
        #   red_at_consecutive_failures    → critical_threshold
        # The `green_at_consecutive_successes` knob no longer exists —
        # any successful probe transitions to green.
        warning_threshold=3,
        critical_threshold=10,
    )


def _read_state(path: Path) -> dict:
    return json.loads(path.read_text())


# Test helpers wrap the current IbkrConnectivityMonitor API:
#   * mocks of `probe_once` (was `_probe`), returning ProbeResult dataclass
#     instances instead of (ok, stage_or_error_str, accounts, elapsed_ms) tuples
#   * `_run_cycle` replicates the inner-loop body of
#     IbkrConnectivityMonitor.run_forever() so the test can drive cycles
#     deterministically without invoking the infinite loop:
#         result = await probe_once()
#         _update_status(result)
#         _write_state()
#         (_maybe_alert is skipped — webhook firing is its own concern)


def _success_result(*, accounts: tuple[str, ...] = ("DUQ12345",), elapsed_ms: float = 5.0):
    from sibyl.monitoring.ibkr_connectivity import ProbeResult

    return ProbeResult(
        ok=True,
        stage="ok",
        managed_accounts=list(accounts),
        elapsed_ms=elapsed_ms,
    )


def _failure_result(*, stage: str, error: str, elapsed_ms: float = 0.3):
    from sibyl.monitoring.ibkr_connectivity import ProbeResult

    return ProbeResult(
        ok=False,
        stage=stage,
        error=error,
        elapsed_ms=elapsed_ms,
    )


async def _run_cycle(monitor, probe_result) -> None:
    """Run one probe-status-write cycle (the body of run_forever's loop)."""
    monitor.probe_once = AsyncMock(return_value=probe_result)
    result = await monitor.probe_once()
    monitor._update_status(result)  # noqa: SLF001
    monitor._write_state()  # noqa: SLF001


def test_green_after_one_success(monitor, probe_state_path: Path) -> None:
    """One successful probe → state=green, consecutive_successes>=1."""
    asyncio.run(_run_cycle(monitor, _success_result()))
    state = _read_state(probe_state_path)
    assert state["state"] == "green"
    assert state["consecutive_successes"] >= 1
    assert state["consecutive_failures"] == 0
    assert state["managed_accounts"] == ["DUQ12345"]


@pytest.mark.parametrize(
    "n_failures,expected_state",
    [
        (1, "green"),  # still green at 1 failure
        (2, "green"),
        (3, "yellow"),  # tip into yellow at 3 (warning_threshold)
        (9, "yellow"),
        (10, "red"),  # tip into red at 10 (critical_threshold)
        (20, "red"),
    ],
)
def test_consecutive_failure_thresholds(
    monitor,
    probe_state_path: Path,
    n_failures: int,
    expected_state: str,
) -> None:
    """state transitions green→yellow at 3 failures, yellow→red at 10."""
    # Prime with a green state
    asyncio.run(_run_cycle(monitor, _success_result(accounts=("DUQ1",))))

    # Then n_failures failed probes (all TCP, doesn't matter which stage for thresholds)
    for _ in range(n_failures):
        asyncio.run(
            _run_cycle(
                monitor,
                _failure_result(stage="tcp", error="ConnectionRefusedError: [Errno 111]"),
            )
        )

    state = _read_state(probe_state_path)
    assert state["state"] == expected_state, (
        f"after {n_failures} consecutive failures, expected state={expected_state}, "
        f"got {state['state']} (consecutive_failures={state['consecutive_failures']})"
    )


@pytest.mark.parametrize(
    "stage,error_text,expected_stage_in_error",
    [
        ("tcp", "ConnectionRefusedError: [Errno 111]", "tcp"),
        ("handshake", "asyncio.TimeoutError", "handshake"),
        ("accounts", "managedAccounts() returned []", "accounts"),
    ],
)
def test_failure_preserves_stage_label(
    monitor,
    probe_state_path: Path,
    stage: str,
    error_text: str,
    expected_stage_in_error: str,
) -> None:
    """The state file's `last_error` field encodes which probe stage failed.

    This is how operators distinguish the four IBKR-red modes from §3
    of the postmortem. If the stage label gets lost, we'd be guessing.
    _update_status concatenates `{stage}: {error}` into `last_error`.
    """
    asyncio.run(_run_cycle(monitor, _failure_result(stage=stage, error=error_text)))
    state = _read_state(probe_state_path)
    assert state["last_error"] == f"{stage}: {error_text}"
    assert expected_stage_in_error in state["last_error"]


def test_recovery_clears_consecutive_failures(monitor, probe_state_path: Path) -> None:
    """One successful probe after failures resets consecutive_failures to 0."""
    for _ in range(5):
        asyncio.run(_run_cycle(monitor, _failure_result(stage="tcp", error="refused")))
    asyncio.run(_run_cycle(monitor, _success_result(accounts=("DUQ1",))))
    state = _read_state(probe_state_path)
    assert state["consecutive_failures"] == 0
    assert state["state"] == "green"

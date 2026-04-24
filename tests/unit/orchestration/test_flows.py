"""Tests for Prefect 2.x flow scaffolding (T3.2).

The flows wrap existing Sibyl code paths. These tests patch the module-level
``_run_*`` callables so no network / LLM / subprocess work is performed.

A session-scoped ``prefect_test_harness`` starts a single temporary Prefect
server that all tests share — bootstrapping is the dominant cost (~3s), so
reuse keeps the suite under a second of real work.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

prefect = pytest.importorskip("prefect")
from prefect.testing.utilities import prefect_test_harness  # noqa: E402

from sibyl.orchestration import flows  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _prefect_harness():
    """Start one ephemeral Prefect server for the whole module.

    ``autouse=True`` so individual tests don't have to remember to request
    the fixture. Using module scope rather than function scope drops the
    per-test setup cost from ~3s to ~50ms.
    """
    with prefect_test_harness():
        yield


@pytest.fixture
def fast_research_flow():
    """Return a research_scout_flow with zero retry/delay for retry tests.

    We override the task's ``retries=0`` so retry logic lives at the flow
    boundary (not nested) and zero out both delays so the test completes
    in < 100ms.
    """
    fast_task = flows.research_scout_task.with_options(retries=0)
    with patch.object(flows, "research_scout_task", fast_task):
        yield flows.research_scout_flow.with_options(retry_delay_seconds=0)


@pytest.fixture
def fast_backtest_flow():
    fast_task = flows.backtest_sweep_task.with_options(retries=0)
    with patch.object(flows, "backtest_sweep_task", fast_task):
        yield flows.backtest_sweep_flow.with_options(retry_delay_seconds=0)


@pytest.fixture
def fast_digest_flow():
    fast_task = flows.supervisor_digest_task.with_options(retries=0)
    with patch.object(flows, "supervisor_digest_task", fast_task):
        yield flows.supervisor_digest_flow.with_options(retry_delay_seconds=0)


# ---------------------------------------------------------------------------
# Happy-path invocation
# ---------------------------------------------------------------------------


def test_research_scout_flow_calls_inner_once():
    """The flow delegates to ``_run_research_scout`` exactly once on success."""
    sentinel = {"sources_scanned": 3, "errors": 0, "output_file": "pending.md"}
    with patch.object(flows, "_run_research_scout", return_value=sentinel) as mock:
        result = flows.research_scout_flow(config_path="cfg.toml")
    assert result == sentinel
    assert mock.call_count == 1
    # Positional or keyword — just assert the path made it through
    args, kwargs = mock.call_args
    assert (args and args[0] == "cfg.toml") or kwargs.get("config_path") == "cfg.toml"


def test_backtest_sweep_flow_passes_config_path():
    """The flow forwards ``config_path`` straight through to the sweep runner."""
    with patch.object(flows, "_run_backtest_sweep", return_value=0) as mock:
        exit_code = flows.backtest_sweep_flow("configs/sweeps/my_sweep.yaml")
    assert exit_code == 0
    assert mock.call_count == 1
    args, kwargs = mock.call_args
    passed = args[0] if args else kwargs.get("config_path")
    assert passed == "configs/sweeps/my_sweep.yaml"


def test_supervisor_digest_flow_calls_generate_digest():
    """The digest flow invokes ``SupervisorAnalyst.generate_digest`` (via the
    ``_run_supervisor_digest`` helper) and returns its dict verbatim."""
    sentinel = {"date": "2026-04-24", "interventions": 0, "health": "green"}
    with patch.object(flows, "_run_supervisor_digest", return_value=sentinel) as mock:
        digest = flows.supervisor_digest_flow()
    assert digest == sentinel
    assert mock.call_count == 1


# ---------------------------------------------------------------------------
# State assertions
# ---------------------------------------------------------------------------


def test_each_flow_returns_completed_state_on_success():
    """With the inner callable succeeding, all three flows reach Completed."""
    with patch.object(flows, "_run_research_scout", return_value={"ok": True}):
        state = flows.research_scout_flow(return_state=True)
        assert state.is_completed(), state
    with patch.object(flows, "_run_backtest_sweep", return_value=0):
        state = flows.backtest_sweep_flow("x.yaml", return_state=True)
        assert state.is_completed(), state
    with patch.object(flows, "_run_supervisor_digest", return_value={"ok": True}):
        state = flows.supervisor_digest_flow(return_state=True)
        assert state.is_completed(), state


# ---------------------------------------------------------------------------
# Retry behaviour
# ---------------------------------------------------------------------------


def test_research_scout_flow_retries_on_inner_exception(fast_research_flow):
    """Flow ``retries=2`` means: 1 initial attempt + up to 2 retries = 3 total.

    Here the inner call fails once then succeeds, so we expect call_count=2
    and a Completed final state.
    """
    side_effects: list = [RuntimeError("transient"), {"ok": True}]
    mock = MagicMock(side_effect=side_effects)
    with patch.object(flows, "_run_research_scout", mock):
        state = fast_research_flow(return_state=True)
    assert state.is_completed()
    assert mock.call_count == 2


def test_backtest_sweep_flow_retries_on_inner_exception(fast_backtest_flow):
    """The sweep flow has retries=1, so 1 initial + 1 retry = 2 attempts max."""
    mock = MagicMock(side_effect=[RuntimeError("boom"), 0])
    with patch.object(flows, "_run_backtest_sweep", mock):
        state = fast_backtest_flow("cfg.yaml", return_state=True)
    assert state.is_completed()
    assert mock.call_count == 2


def test_supervisor_digest_flow_retries_on_inner_exception(fast_digest_flow):
    """Same as the research flow: retries=2 → up to 3 attempts total."""
    mock = MagicMock(side_effect=[RuntimeError("flake"), RuntimeError("flake2"), {"ok": True}])
    with patch.object(flows, "_run_supervisor_digest", mock):
        state = fast_digest_flow(return_state=True)
    assert state.is_completed()
    assert mock.call_count == 3


# ---------------------------------------------------------------------------
# Metadata sanity checks
# ---------------------------------------------------------------------------


def test_flow_retry_configuration():
    """Lock in the retry counts so accidental decorator edits fail loudly."""
    assert flows.research_scout_flow.retries == 2
    assert flows.backtest_sweep_flow.retries == 1
    assert flows.supervisor_digest_flow.retries == 2


def test_backtest_flow_timeout_is_six_hours():
    """The sweep flow has a 6h wall-clock timeout per T3.2 spec."""
    assert flows.backtest_sweep_flow.timeout_seconds == 6 * 60 * 60

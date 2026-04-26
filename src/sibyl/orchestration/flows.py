"""Prefect flow definitions for Sibyl orchestration (T3.2).

Three initial flows map to existing systemd timers:

=========================  ====================================  ============
Flow                       Backing module                        Timer
=========================  ====================================  ============
research_scout_flow        sibyl.research.scout.ResearchScout    hourly (planned)
backtest_sweep_flow        scripts/backtest_sweep.py from-yaml   2am daily
supervisor_digest_flow     sibyl.supervisor.analyst.             6am daily
                           SupervisorAnalyst.generate_digest
=========================  ====================================  ============

Each flow is decorated with ``@flow(...)`` and calls one or more ``@task``
helpers. The helpers are *thin* — they import from the existing code paths
so the flow has no duplicated business logic. This keeps Prefect a pure
orchestration layer on top of the current modules.

Testing
-------
Flows can be invoked directly in tests — no running Prefect server is
required. Tests patch the ``_run_*`` module-level callables that the
``@task``s delegate to. Doing it at the module level (rather than patching
the task object) keeps the patch target stable across Prefect versions.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from prefect import flow, task

# ---------------------------------------------------------------------------
# Inner callables (patch targets for tests)
# ---------------------------------------------------------------------------
#
# These module-level functions are what tests monkey-patch. They each perform
# the real work by delegating to the existing Sibyl code paths. The flows
# below wrap them in ``@task`` and ``@flow`` decorators.


def _run_research_scout(
    config_path: str | Path = "configs/research_sources.toml",
) -> dict[str, Any]:
    """Invoke the research scout sweep and return a summary dict.

    Wraps ``sibyl.research.scout.ResearchScout.run_sweep``. The scout writes
    its pending-review markdown to disk; this helper returns a small summary
    so Prefect logs capture what happened.
    """
    from sibyl.research.scout import ResearchScout

    scout = ResearchScout(config_path=config_path)
    results = scout.run_sweep()
    out_path = scout.write_pending(results) if results else None
    return {
        "sources_scanned": len(results),
        "errors": sum(1 for r in results if r.error),
        "output_file": str(out_path) if out_path else None,
    }


def _run_backtest_sweep(config_path: str) -> int:
    """Invoke ``scripts/backtest_sweep.py from-yaml <config_path>``.

    Returns the exit code from ``backtest_sweep.main`` (0 on full success).
    We call ``main()`` directly rather than shelling out so Prefect captures
    the exception / exit context cleanly.
    """
    # Imported lazily to avoid forcing the scripts/ path on PYTHONPATH at
    # module import time — the Prefect scheduler may import flows.py in an
    # environment that has not yet configured scripts/.
    import importlib.util
    import sys

    script_path = Path(__file__).resolve().parents[3] / "scripts" / "backtest_sweep.py"
    if not script_path.is_file():
        raise FileNotFoundError(f"backtest_sweep.py not found at {script_path}")

    spec = importlib.util.spec_from_file_location("sibyl_backtest_sweep", script_path)
    if spec is None or spec.loader is None:  # pragma: no cover — defensive
        raise RuntimeError(f"Could not load spec for {script_path}")
    module = importlib.util.module_from_spec(spec)
    # Register under a stable name so repeated invocations reuse the module.
    sys.modules.setdefault("sibyl_backtest_sweep", module)
    spec.loader.exec_module(module)

    exit_code = module.main(["from-yaml", config_path])
    return int(exit_code)


def _run_supervisor_digest() -> dict[str, Any]:
    """Invoke ``SupervisorAnalyst.generate_digest`` and return the digest.

    The analyst writes the digest to ``data/supervisor_digest.json`` as a
    side effect; we return the dict so Prefect logs the summary inline.
    """
    from sibyl.supervisor.analyst import SupervisorAnalyst

    analyst = SupervisorAnalyst()
    digest = analyst.generate_digest()
    return digest


# ---------------------------------------------------------------------------
# Tasks
# ---------------------------------------------------------------------------


@task(name="research-scout-task", retries=1, retry_delay_seconds=30)
def research_scout_task(
    config_path: str | Path = "configs/research_sources.toml",
) -> dict[str, Any]:
    """Task wrapper around :func:`_run_research_scout`."""
    return _run_research_scout(config_path)


@task(name="backtest-sweep-task", retries=0)
def backtest_sweep_task(config_path: str) -> int:
    """Task wrapper around :func:`_run_backtest_sweep`.

    Retries are disabled at the task level because the parent flow owns the
    retry budget — sweeps are expensive (hours long) and we only want one
    retry at the flow boundary, not nested retries inside the task.
    """
    return _run_backtest_sweep(config_path)


@task(name="supervisor-digest-task", retries=1, retry_delay_seconds=30)
def supervisor_digest_task() -> dict[str, Any]:
    """Task wrapper around :func:`_run_supervisor_digest`."""
    return _run_supervisor_digest()


# ---------------------------------------------------------------------------
# Flows
# ---------------------------------------------------------------------------


@flow(
    name="research-scout",
    description="Hourly scout of configured research sources (arxiv/reddit/web/github/hn/twitter).",
    retries=2,
    retry_delay_seconds=60,
    timeout_seconds=1800,  # 30 min — scout is network-bound but should never block this long
)
def research_scout_flow(
    config_path: str | Path = "configs/research_sources.toml",
) -> dict[str, Any]:
    """Prefect flow wrapping the research scout sweep.

    Tags: ``["research", "hourly"]`` (attached via the Prefect deployment,
    not the flow decorator — tags on deployments are the 2.x idiom).
    """
    return cast(dict[str, Any], research_scout_task(config_path))


@flow(
    name="backtest-sweep",
    description="Nightly backtest parameter sweep driven by a YAML grid spec.",
    retries=1,
    retry_delay_seconds=300,
    timeout_seconds=6 * 60 * 60,  # 6h
)
def backtest_sweep_flow(config_path: str) -> int:
    """Prefect flow wrapping ``scripts/backtest_sweep.py from-yaml``.

    Tags: ``["backtest", "nightly"]`` (attached on the deployment).
    """
    return cast(int, backtest_sweep_task(config_path))


@flow(
    name="supervisor-digest",
    description="Daily Claude Haiku diagnostic digest from SupervisorAnalyst.",
    retries=2,
    retry_delay_seconds=60,
    timeout_seconds=600,  # 10 min — Haiku call is quick
)
def supervisor_digest_flow() -> dict[str, Any]:
    """Prefect flow wrapping ``SupervisorAnalyst.generate_digest``.

    Tags: ``["supervisor", "daily"]`` (attached on the deployment).
    """
    return cast(dict[str, Any], supervisor_digest_task())


__all__ = [
    "backtest_sweep_flow",
    "backtest_sweep_task",
    "research_scout_flow",
    "research_scout_task",
    "supervisor_digest_flow",
    "supervisor_digest_task",
    "_run_backtest_sweep",
    "_run_research_scout",
    "_run_supervisor_digest",
]

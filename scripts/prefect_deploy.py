#!/usr/bin/env python3
"""Register Sibyl Prefect deployments (T3.2).

Run this script once the Prefect server is up (see
``deploy/docker-compose.prefect.yml``). It registers the three scaffolded
flows as deployments and attaches cron schedules that match the current
systemd timers.

Usage
-----

.. code-block:: bash

    # Ensure the Prefect API URL is set (otherwise defaults to
    # http://127.0.0.1:4200/api):
    export PREFECT_API_URL="http://127.0.0.1:4200/api"

    uv run --extra orchestration python scripts/prefect_deploy.py

    # Inspect deployments:
    uv run prefect deployment ls

Schedules
---------

=========================  ==================  ==================================
Flow                       Cron (UTC)          Systemd equivalent
=========================  ==================  ==================================
research-scout             ``0 * * * *``        hourly
backtest-sweep             ``0 2 * * *``        sibyl-backtest-sweep.timer (02:00)
supervisor-digest          ``0 6 * * *``        sibyl-supervisor-digest.timer (06:00)
=========================  ==================  ==================================

The deployments here are ``deployment.from_source(None, ...)`` style — they
assume the flow code lives in the same Python environment as the Prefect
worker. If/when we move to a dedicated worker pool with code served from
Git, swap the ``from_source`` source URL to the Sibyl Git remote.

This script is idempotent: re-running updates existing deployments in place.
"""

from __future__ import annotations

import os
import sys

from sibyl.orchestration.flows import (
    backtest_sweep_flow,
    research_scout_flow,
    supervisor_digest_flow,
)


def _default_backtest_config_path() -> str:
    """Return a sensible default sweep YAML for the scheduled nightly run.

    Operators can override by editing this script or, preferably, by running
    ``prefect deployment run backtest-sweep/nightly -p config_path=...``.
    """
    return "configs/sweeps/nightly.yaml"


def register_deployments() -> list[str]:
    """Register all three flows as Prefect deployments with cron schedules.

    Returns the list of deployment names created/updated. Uses the Prefect
    SDK's ``flow.serve()``-style deploy API for compatibility with both
    Prefect 2.x and 3.x. See
    https://docs.prefect.io/latest/concepts/deployments/ for details.
    """
    # Prefect 2.x: ``flow.deploy(...)``. Prefect 3.x also supports
    # ``flow.deploy(...)``; the signature is forward-compatible.
    # We call ``.to_deployment(...)`` + ``.apply()`` for the broadest
    # compatibility across Prefect versions.
    names: list[str] = []

    research_dep = research_scout_flow.to_deployment(
        name="hourly",
        cron="0 * * * *",
        tags=["research", "hourly"],
        description="Scout configured research sources once per hour.",
    )
    research_dep.apply()
    names.append("research-scout/hourly")

    backtest_dep = backtest_sweep_flow.to_deployment(
        name="nightly",
        cron="0 2 * * *",
        tags=["backtest", "nightly"],
        description="Nightly backtest parameter sweep at 02:00 UTC.",
        parameters={"config_path": _default_backtest_config_path()},
    )
    backtest_dep.apply()
    names.append("backtest-sweep/nightly")

    digest_dep = supervisor_digest_flow.to_deployment(
        name="daily",
        cron="0 6 * * *",
        tags=["supervisor", "daily"],
        description="Daily Claude Haiku diagnostic digest at 06:00 UTC.",
    )
    digest_dep.apply()
    names.append("supervisor-digest/daily")

    return names


def main() -> int:
    # Default the API URL to the local compose server if the caller did not
    # set one. This prevents the deploy call from talking to Prefect Cloud
    # by accident.
    os.environ.setdefault("PREFECT_API_URL", "http://127.0.0.1:4200/api")

    print(f"[prefect-deploy] PREFECT_API_URL={os.environ['PREFECT_API_URL']}")
    try:
        names = register_deployments()
    except Exception as exc:  # noqa: BLE001 — surface any SDK error verbatim
        print(f"[prefect-deploy] FAILED: {exc}", file=sys.stderr)
        return 1

    for name in names:
        print(f"[prefect-deploy] deployed {name}")
    print(f"[prefect-deploy] {len(names)} deployment(s) registered.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

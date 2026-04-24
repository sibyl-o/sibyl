"""Prefect 2.x-style orchestration scaffolding (T3.2).

This package stands up a Prefect workflow layer *alongside* — not instead of —
the existing 18 systemd timers in ``deploy/systemd/``. The migration plan is:

1. Prefect runs 2-3 low-risk timer-driven jobs in parallel with systemd.
2. Operator compares logs for 2 weeks per job.
3. Critical-path jobs (Festina, put-write, funding-harvest) stay on systemd
   until Prefect reliability is validated.

All flows are declared with Prefect 2.x decorators (``@flow``/``@task``) and
are importable without a running Prefect server — they are plain callables
that can be invoked directly by tests.

Use ``uv sync --extra orchestration`` to install the optional Prefect
dependency before importing ``sibyl.orchestration.flows``.
"""

from __future__ import annotations

__all__ = [
    "flows",
]

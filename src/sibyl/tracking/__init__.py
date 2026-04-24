"""Sibyl experiment tracking subpackage.

Thin wrapper around MLflow for walk-forward retrain runs. ``mlflow`` is
an optional dependency — if it is not installed on the caller's env,
``log_walkforward_run`` becomes a warning-only no-op so the autopilot
retrain loop is never blocked by a missing tracker.

See ``deploy/docker/mlflow-compose.yml`` for the server deployment.
"""

from sibyl.tracking.mlflow_hook import log_walkforward_run

__all__ = ["log_walkforward_run"]

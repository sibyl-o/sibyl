# Tracking

Experiment tracking for the walk-forward retrain autopilot — a thin, fail-open MLflow wrapper that records one run per promotion decision so operators can compare candidate vs production models in the MLflow UI.

## Components

| Module | Purpose |
|--------|---------|
| `mlflow_hook.py` | `log_walkforward_run(domain, candidate, production, decision, promoted_to, ...)` — logs candidate/production model ids, a config hash, IC/Sharpe/hit-rate metrics, their deltas, and decision tags to MLflow. Returns the run id, or `""` if mlflow is missing or any error occurs. Never raises. |

## Notes

- `mlflow` is an **optional** dependency (not in core deps). If missing, the call warns once and becomes a no-op — the autopilot retrain loop is never blocked.
- Tracking URI resolution: explicit `tracking_uri` arg → `MLFLOW_TRACKING_URI` env → MLflow default (`./mlruns`).
- Default experiment name: `sibyl-autopilot-<domain>`.
- Deployed MLflow server: `deploy/docker/mlflow-compose.yml` (`http://127.0.0.1:5000` on the GMK).

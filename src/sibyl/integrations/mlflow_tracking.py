"""MLflow experiment tracking for Sibyl training runs.

Wraps MLflow to provide structured logging for model training:
    - Hyperparameters, metrics, feature importance
    - Model artifacts (XGBoost model files, feature lists, calibration)
    - Model registry for version comparison and promotion

Usage:
    from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

    with SibylMLflowTracker("crypto-training") as tracker:
        metrics = trainer.train(..., tracker=tracker)
        tracker.register_model("crypto-model", "v5")
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class SibylMLflowTracker:
    """Structured MLflow tracker for Sibyl training experiments."""

    def __init__(
        self,
        experiment_name: str = "sibyl-training",
        tracking_uri: str | None = None,
        run_name: str | None = None,
        tags: dict[str, str] | None = None,
    ) -> None:
        import mlflow

        if tracking_uri:
            mlflow.set_tracking_uri(tracking_uri)

        mlflow.set_experiment(experiment_name)

        self._mlflow = mlflow
        self._run_name = run_name
        self._tags = tags or {}
        self._run: Any = None

    def __enter__(self) -> SibylMLflowTracker:
        self._run = self._mlflow.start_run(
            run_name=self._run_name,
            tags=self._tags,
        )
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._run is not None:
            self._mlflow.end_run()
            self._run = None

    def log_params(self, params: dict[str, Any]) -> None:
        """Log hyperparameters, flattening nested dicts."""
        flat = self._flatten(params)
        self._mlflow.log_params(flat)

    def log_metrics(self, metrics: dict[str, Any]) -> None:
        """Log evaluation metrics (only numeric values)."""
        for k, v in metrics.items():
            if isinstance(v, (int, float)):
                self._mlflow.log_metric(k, v)

    def log_feature_importance(self, importance: dict[str, float]) -> None:
        """Log per-feature importance as individual metrics."""
        for name, value in importance.items():
            self._mlflow.log_metric(f"importance/{name}", value)

    def log_artifact(self, path: str) -> None:
        """Log a single file as an artifact."""
        self._mlflow.log_artifact(path)

    def log_artifacts_dir(self, path: str) -> None:
        """Log all files in a directory as artifacts."""
        if Path(path).is_dir():
            self._mlflow.log_artifacts(path)

    def log_dataset_info(
        self,
        n_train: int,
        n_val: int,
        assets: list[str] | None = None,
        data_hash: str | None = None,
    ) -> None:
        """Log dataset metadata."""
        self._mlflow.log_params(
            {
                "n_train": n_train,
                "n_val": n_val,
                "assets": ",".join(assets) if assets else "",
            }
        )
        if data_hash:
            self._mlflow.log_param("data_hash", data_hash)

    def register_model(self, name: str, version: str | None = None) -> None:
        """Register the current run's model in MLflow model registry."""
        if self._run is None:
            logger.warning("No active run — cannot register model")
            return

        run_id = self._run.info.run_id
        model_uri = f"runs:/{run_id}/artifacts"

        try:
            result = self._mlflow.register_model(model_uri, name)
            logger.info(
                "Registered model '%s' version %s",
                name,
                result.version,
            )
        except Exception:
            logger.warning("Model registration failed", exc_info=True)

    @property
    def run_id(self) -> str | None:
        """Return current run ID, or None."""
        if self._run is not None:
            return str(self._run.info.run_id)
        return None

    @staticmethod
    def _flatten(d: dict[str, Any], prefix: str = "") -> dict[str, Any]:
        """Flatten nested dict with dot-separated keys."""
        items: dict[str, Any] = {}
        for k, v in d.items():
            key = f"{prefix}{k}" if not prefix else f"{prefix}.{k}"
            if isinstance(v, dict):
                items.update(SibylMLflowTracker._flatten(v, key))
            elif isinstance(v, (list, tuple)):
                items[key] = str(v)
            else:
                items[key] = v
        return items

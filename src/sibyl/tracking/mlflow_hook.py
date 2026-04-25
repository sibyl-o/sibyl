"""MLflow hook for the walk-forward retrain autopilot.

``log_walkforward_run`` records one MLflow run per autopilot promotion
decision so operators can compare candidate vs production side-by-side
in the MLflow UI and query historical decisions.

The ``mlflow`` Python library is intentionally an **optional** dependency
(not listed in the core ``pyproject.toml`` deps). If it is not installed,
this module logs a warning once and ``log_walkforward_run`` returns an
empty string so the caller never crashes. The autopilot loop wraps the
call in try/except anyway; this double-layer safety is deliberate.

Tracking URI resolution order:
    1. Explicit ``tracking_uri`` arg (tests pass a ``sqlite:///...`` URI)
    2. ``MLFLOW_TRACKING_URI`` environment variable
    3. Default — whatever MLflow resolves itself (usually ``./mlruns``).

The deployed Sibyl server (``deploy/docker/mlflow-compose.yml``) runs on
``http://127.0.0.1:5000`` on the GMK; operators typically set
``MLFLOW_TRACKING_URI=http://127.0.0.1:5000`` in their shell.

Example:
    >>> from sibyl.tracking import log_walkforward_run
    >>> cand = {"model_id": "crypto_v17",
    ...         "metrics": {"ic": 0.12, "sharpe": 1.4, "hit_rate": 0.58}}
    >>> prod = {"model_id": "crypto_v16b",
    ...         "metrics": {"ic": 0.10, "sharpe": 1.2, "hit_rate": 0.55}}
    >>> run_id = log_walkforward_run(
    ...     domain="crypto",
    ...     candidate=cand,
    ...     production=prod,
    ...     decision="promoted_to_shadow",
    ...     promoted_to="shadow_production",
    ... )
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

_MISSING_MLFLOW_WARNED = False


def _load_mlflow() -> Any | None:
    """Import mlflow lazily. Warn once if it is not installed."""
    global _MISSING_MLFLOW_WARNED
    try:
        import mlflow  # type: ignore[import-not-found]
    except ImportError:
        if not _MISSING_MLFLOW_WARNED:
            logger.warning(
                "mlflow is not installed; log_walkforward_run() is a no-op. "
                "Install with `uv pip install mlflow` to enable experiment tracking."
            )
            _MISSING_MLFLOW_WARNED = True
        return None
    return mlflow


def _config_hash(candidate: dict[str, Any]) -> str:
    """Short deterministic hash of the candidate's config (or metrics fallback)."""
    payload: Any
    if "config" in candidate:
        payload = candidate["config"]
    elif "params" in candidate:
        payload = candidate["params"]
    else:
        # Fall back to hashing the metrics dict so we still produce a
        # stable identifier per candidate record.
        payload = candidate.get("metrics", {})
    try:
        raw = json.dumps(payload, sort_keys=True, default=str)
    except (TypeError, ValueError):
        raw = repr(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _get_metrics(bundle: dict[str, Any]) -> dict[str, float]:
    """Extract a flat metrics dict from either a nested or flat candidate."""
    metrics = bundle.get("metrics") if isinstance(bundle, dict) else None
    if isinstance(metrics, dict):
        return {k: v for k, v in metrics.items() if isinstance(v, (int, float))}
    # Flat fallback: maybe the caller passed {"ic": 0.1, ...} directly.
    return {
        k: v
        for k, v in bundle.items()
        if k in {"ic", "sharpe", "hit_rate"} and isinstance(v, (int, float))
    }


def log_walkforward_run(
    domain: str,
    candidate: dict[str, Any],
    production: dict[str, Any],
    decision: str,
    promoted_to: str | None,
    *,
    tracking_uri: str | None = None,
    experiment_name: str | None = None,
) -> str:
    """Log a walk-forward retrain decision to MLflow.

    Args:
        domain: One of the seven Sibyl domains
            ("crypto", "equities", "nfl", "mlb", "nhl", "weather", "economics").
        candidate: Dict describing the newly-trained model. Expected keys:
            ``model_id`` (str), ``metrics`` (dict with ``ic``/``sharpe``/``hit_rate``),
            and optionally ``config`` or ``params`` for hashing.
        production: Same shape as ``candidate`` for the incumbent model.
            May be empty / missing keys if there is no current production.
        decision: Gate verdict. Canonical values:
            ``{"promoted_to_shadow", "rejected", "promoted_to_production"}``.
            Other strings (e.g. "train_failed", "no_production") are also
            accepted and passed through as tags.
        promoted_to: Target registry status after promotion
            (``"shadow_production"``, ``"production"``) or None for rejects.
        tracking_uri: Override the MLflow tracking URI (tests use
            ``sqlite:///tmp/test.db``). If None, uses
            ``MLFLOW_TRACKING_URI`` env var or the MLflow default.
        experiment_name: Override the experiment name. Defaults to
            ``"sibyl-autopilot-<domain>"``.

    Returns:
        The MLflow run_id (str) on success, or "" if mlflow is not
        installed or any error prevented logging. Never raises.

    Note:
        ``mlflow`` is an **optional** dependency. Missing → warn + no-op.
    """
    mlflow = _load_mlflow()
    if mlflow is None:
        return ""

    try:
        if tracking_uri:
            mlflow.set_tracking_uri(tracking_uri)
        elif os.getenv("MLFLOW_TRACKING_URI"):
            mlflow.set_tracking_uri(os.environ["MLFLOW_TRACKING_URI"])

        exp_name = experiment_name or f"sibyl-autopilot-{domain}"
        mlflow.set_experiment(exp_name)

        cand_metrics = _get_metrics(candidate)
        prod_metrics = _get_metrics(production)
        cand_model_id = str(candidate.get("model_id") or "")
        prod_model_id = str(production.get("model_id") or "")

        tags: dict[str, str] = {
            "domain": domain,
            "decision": decision,
            "promoted_to": promoted_to or "none",
        }

        params: dict[str, Any] = {
            "domain": domain,
            "candidate_model_id": cand_model_id,
            "production_model_id": prod_model_id,
            "config_hash": _config_hash(candidate),
        }

        metrics_to_log: dict[str, float] = {}
        for key in ("ic", "sharpe", "hit_rate"):
            if key in cand_metrics:
                metrics_to_log[f"candidate_{key}"] = float(cand_metrics[key])
            if key in prod_metrics:
                metrics_to_log[f"production_{key}"] = float(prod_metrics[key])
            if key in cand_metrics and key in prod_metrics:
                delta_name = "Sharpe_delta" if key == "sharpe" else f"{key.upper()}_delta"
                # Canonical metric keys: IC_delta, Sharpe_delta, hit_rate_delta.
                if key == "hit_rate":
                    delta_name = "hit_rate_delta"
                metrics_to_log[delta_name] = float(cand_metrics[key]) - float(prod_metrics[key])

        run_name = f"{domain}-{cand_model_id or 'candidate'}"
        with mlflow.start_run(run_name=run_name, tags=tags) as run:
            mlflow.log_params(params)
            for m_key, m_val in metrics_to_log.items():
                mlflow.log_metric(m_key, m_val)
            run_id = run.info.run_id
        return str(run_id)

    except Exception:  # noqa: BLE001 — tracking must never block the caller
        logger.warning("log_walkforward_run failed; continuing without tracking", exc_info=True)
        return ""


__all__ = ["log_walkforward_run"]

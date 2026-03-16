"""Label horizon optimization for financial forecasting.

Domain-agnostic utility to train models at multiple label horizons and
select the best.  Crypto uses expiry_days filtering; equities recomputes
forward returns per horizon.

The optimizer is stateless: takes a ``train_fn`` callback that trains a
model for a given horizon and returns ``(model, metrics_dict)``.

Reference: label-horizon-optimization-for-financial-forecasting [strategy, P2].
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class HorizonResult:
    """Result for a single horizon."""

    horizon: int
    metrics: dict[str, float]
    model: Any | None = None
    n_train: int = 0
    n_val: int = 0


@dataclass
class HorizonOptimizationResult:
    """Result of horizon optimization across multiple horizons."""

    best_horizon: int
    best_metric_name: str
    best_metric_value: float
    all_results: list[HorizonResult]
    comparison_table: dict[int, dict[str, float]]

    @property
    def horizon_ranking(self) -> list[int]:
        """Horizons sorted by the primary metric (best first)."""
        metric = self.best_metric_name
        # Determine direction from best_metric_value
        items = [(r.horizon, r.metrics.get(metric, float("inf"))) for r in self.all_results]
        items.sort(key=lambda x: x[1])
        return [h for h, _ in items]


class HorizonOptimizer:
    """Domain-agnostic horizon optimizer.

    Takes a ``train_fn`` callback and evaluates it across multiple horizons.

    Parameters
    ----------
    horizons : list[int]
        Candidate horizons (e.g. days: [1, 3, 7, 14] for crypto,
        [5, 21, 63, 126] for equities).
    metric_name : str
        Name of the metric to optimize (must appear in train_fn's returned dict).
    metric_direction : str
        ``"minimize"`` (e.g. Brier score) or ``"maximize"`` (e.g. accuracy, IC).
    """

    def __init__(
        self,
        horizons: list[int],
        metric_name: str = "brier",
        metric_direction: str = "minimize",
    ) -> None:
        if not horizons:
            raise ValueError("horizons must be non-empty")
        if metric_direction not in ("minimize", "maximize"):
            raise ValueError(
                f"metric_direction must be 'minimize' or 'maximize', got {metric_direction!r}"
            )
        self._horizons = list(horizons)
        self._metric_name = metric_name
        self._direction = metric_direction

    def optimize(
        self,
        train_fn: Callable[[int], tuple[Any, dict[str, float]]],
        *,
        keep_all_models: bool = False,
    ) -> HorizonOptimizationResult:
        """Run optimization across all horizons.

        Parameters
        ----------
        train_fn : Callable[[int], tuple[model, metrics_dict]]
            Function that takes a horizon (int) and returns ``(model, metrics)``.
            The metrics dict must contain ``self._metric_name``.
        keep_all_models : bool
            If True, store models for all horizons (memory-heavy).
            If False, only store the best model.

        Returns
        -------
        HorizonOptimizationResult
        """
        results: list[HorizonResult] = []
        comparison: dict[int, dict[str, float]] = {}

        for horizon in self._horizons:
            logger.info("Training horizon=%d...", horizon)
            try:
                model, metrics = train_fn(horizon)
            except Exception:
                logger.warning("Horizon %d failed", horizon, exc_info=True)
                continue

            result = HorizonResult(
                horizon=horizon,
                metrics=metrics,
                model=model if keep_all_models else None,
            )
            results.append(result)
            comparison[horizon] = dict(metrics)

        if not results:
            raise RuntimeError("All horizons failed to train")

        # Find best by metric
        if self._direction == "minimize":
            best = min(results, key=lambda r: r.metrics.get(self._metric_name, float("inf")))
        else:
            best = max(results, key=lambda r: r.metrics.get(self._metric_name, float("-inf")))

        best_value = best.metrics.get(self._metric_name, float("nan"))

        # If not keeping all models, re-train best to store model
        if not keep_all_models:
            model, _ = train_fn(best.horizon)
            best.model = model

        logger.info(
            "Best horizon=%d, %s=%.4f (direction=%s)",
            best.horizon,
            self._metric_name,
            best_value,
            self._direction,
        )

        return HorizonOptimizationResult(
            best_horizon=best.horizon,
            best_metric_name=self._metric_name,
            best_metric_value=best_value,
            all_results=results,
            comparison_table=comparison,
        )

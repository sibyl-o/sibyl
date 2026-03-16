"""Hardware-aware ensemble pruning for latency-budgeted inference.

Profiles expert inference latency and greedily prunes the slowest experts
until a wall-clock latency budget is satisfied, maximising accuracy subject
to the time constraint.  The greedy ordering uses a composite *value score*
that blends normalised accuracy and normalised latency with configurable
weights.

The algorithm is a constrained variant of the ordered pruning procedure from:

    Margineantu, D. & Dietterich, T. (1997).  "Pruning Adaptive Boosting."
    Proceedings of the Fourteenth International Conference on Machine Learning
    (ICML), pp. 211-218.

Usage::

    from sibyl.learning.ensemble_pruning import (
        HardwareAwareEnsemblePruner,
        EnsemblePruningConfig,
        ExpertProfile,
    )

    profiles = [
        ExpertProfile(name="xgb", latency_ms=12.0, accuracy=0.85),
        ExpertProfile(name="tft", latency_ms=45.0, accuracy=0.88),
        ExpertProfile(name="kan", latency_ms=80.0, accuracy=0.82),
    ]
    pruner = HardwareAwareEnsemblePruner(EnsemblePruningConfig(latency_budget_ms=50.0))
    result = pruner.prune(profiles)
    # result.kept_experts, result.total_latency_ms, result.speedup_ratio
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EnsemblePruningConfig:
    """Configuration for hardware-aware ensemble pruning.

    Attributes:
        latency_budget_ms: Total ensemble latency budget in milliseconds.
        min_experts: Minimum number of experts to retain after pruning.
        profiling_samples: Number of forward passes used to estimate latency.
        accuracy_weight: Importance of accuracy in the value score.
        latency_weight: Importance of (normalised) latency cost in the value
            score.  The score is ``accuracy_weight * acc - latency_weight *
            (latency / budget)``.
    """

    latency_budget_ms: float = 100.0
    min_experts: int = 2
    profiling_samples: int = 50
    accuracy_weight: float = 0.7
    latency_weight: float = 0.3


# ---------------------------------------------------------------------------
# Expert profile (mutable — latency / predictions filled after profiling)
# ---------------------------------------------------------------------------


@dataclass
class ExpertProfile:
    """Profiled metadata for a single ensemble expert."""

    name: str
    latency_ms: float
    accuracy: float
    predictions: np.ndarray | None = field(default=None, repr=False)


# ---------------------------------------------------------------------------
# Pruning result
# ---------------------------------------------------------------------------


@dataclass
class PruningResult:
    """Outcome of a pruning pass."""

    kept_experts: list[str]
    dropped_experts: list[str]
    total_latency_ms: float
    accuracy_delta: float
    speedup_ratio: float
    kept_profiles: list[ExpertProfile]


# ---------------------------------------------------------------------------
# Main class
# ---------------------------------------------------------------------------


class HardwareAwareEnsemblePruner:
    """Greedy latency-budgeted ensemble pruner.

    Sorts experts by a composite value score (accuracy vs. latency) and
    iteratively drops the lowest-value expert until the total latency fits
    within the configured budget or the minimum expert count is reached.

    Reference
    ---------
    Margineantu, D. & Dietterich, T. (1997).  "Pruning Adaptive Boosting."
    *Proceedings of the Fourteenth International Conference on Machine
    Learning (ICML)*, pp. 211-218.
    """

    def __init__(self, config: EnsemblePruningConfig | None = None) -> None:
        self.config = config or EnsemblePruningConfig()

    # -- public API ---------------------------------------------------------

    def prune(
        self,
        experts: list[ExpertProfile],
        X_val: np.ndarray | None = None,
        y_val: np.ndarray | None = None,
    ) -> PruningResult:
        """Prune experts to satisfy the latency budget.

        Parameters
        ----------
        experts:
            Pre-profiled expert metadata (name, latency, accuracy, optional
            predictions).
        X_val:
            Validation features — unused by the greedy path but reserved for
            future accuracy-aware refinement.
        y_val:
            Validation labels — used to compute ensemble accuracy when
            expert predictions are available.

        Returns
        -------
        PruningResult
            Which experts were kept / dropped, total latency, accuracy
            change, and speed-up ratio.
        """
        if not experts:
            logger.warning("ensemble_pruning.empty_experts")
            return PruningResult(
                kept_experts=[],
                dropped_experts=[],
                total_latency_ms=0.0,
                accuracy_delta=0.0,
                speedup_ratio=1.0,
                kept_profiles=[],
            )

        # If y_val is provided, backfill individual accuracy from predictions
        # so that value scoring uses real accuracy instead of the 0.0 default.
        if y_val is not None:
            y_arr = np.asarray(y_val).ravel()
            for e in experts:
                if e.accuracy == 0.0 and e.predictions is not None:
                    preds = np.asarray(e.predictions).ravel()
                    if len(preds) == len(y_arr):
                        e.accuracy = float(np.mean(preds == y_arr))

        original_latency = sum(e.latency_ms for e in experts)
        original_accuracy = self._compute_ensemble_accuracy(experts, y_val)

        kept, dropped = self._greedy_prune(list(experts))

        new_latency = sum(e.latency_ms for e in kept)
        new_accuracy = self._compute_ensemble_accuracy(kept, y_val)

        speedup = original_latency / new_latency if new_latency > 0 else 1.0

        logger.info(
            "ensemble_pruning.done",
            kept=len(kept),
            dropped=len(dropped),
            latency_ms=round(new_latency, 2),
            speedup=round(speedup, 2),
        )

        return PruningResult(
            kept_experts=[e.name for e in kept],
            dropped_experts=[e.name for e in dropped],
            total_latency_ms=new_latency,
            accuracy_delta=new_accuracy - original_accuracy,
            speedup_ratio=speedup,
            kept_profiles=kept,
        )

    def profile_expert(
        self,
        expert_fn: Callable[..., Any],
        X: np.ndarray,
        name: str,
    ) -> ExpertProfile:
        """Time *expert_fn(X)* and return a populated :class:`ExpertProfile`.

        Parameters
        ----------
        expert_fn:
            Callable that accepts an ndarray and returns predictions.
        X:
            Input data passed to *expert_fn* on each profiling iteration.
        name:
            Human-readable expert name.

        Returns
        -------
        ExpertProfile
            With ``latency_ms`` set to the mean wall-clock time.
        """
        n_samples = max(1, self.config.profiling_samples)
        times: list[float] = []

        predictions = None
        for _ in range(n_samples):
            t0 = time.perf_counter()
            predictions = expert_fn(X)
            t1 = time.perf_counter()
            times.append((t1 - t0) * 1000.0)  # seconds → ms

        avg_ms = float(np.mean(times))

        logger.debug(
            "ensemble_pruning.profiled",
            expert=name,
            latency_ms=round(avg_ms, 4),
            samples=n_samples,
        )

        # Compute accuracy from predictions + y_val if available.
        acc = 0.0
        if predictions is not None and hasattr(X, "__len__"):
            # predictions are the model's output; accuracy requires labels
            # which profile_expert doesn't have — leave at 0.0.
            # Callers should set accuracy on the returned profile if known.
            pass

        return ExpertProfile(
            name=name,
            latency_ms=avg_ms,
            accuracy=acc,
            predictions=predictions,
        )

    # -- scoring ------------------------------------------------------------

    def _compute_value_score(self, profile: ExpertProfile) -> float:
        """Composite value: higher is better.

        ``accuracy_weight * accuracy - latency_weight * (latency / budget)``
        """
        budget = self.config.latency_budget_ms
        normalised_latency = profile.latency_ms / budget if budget > 0 else 0.0
        return (
            self.config.accuracy_weight * profile.accuracy
            - self.config.latency_weight * normalised_latency
        )

    # -- greedy pruning -----------------------------------------------------

    def _greedy_prune(
        self,
        profiles: list[ExpertProfile],
    ) -> tuple[list[ExpertProfile], list[ExpertProfile]]:
        """Remove lowest-value experts until budget is met.

        Stops when:
        * Total latency <= budget, **or**
        * Only ``min_experts`` remain.
        """
        dropped: list[ExpertProfile] = []

        while len(profiles) > self.config.min_experts:
            total = sum(p.latency_ms for p in profiles)
            if total <= self.config.latency_budget_ms:
                break

            # Find the expert with the lowest value score
            worst_idx = min(
                range(len(profiles)),
                key=lambda i: self._compute_value_score(profiles[i]),
            )
            dropped.append(profiles.pop(worst_idx))

        return profiles, dropped

    # -- ensemble accuracy --------------------------------------------------

    def _compute_ensemble_accuracy(
        self,
        kept: list[ExpertProfile],
        y_val: np.ndarray | None,
    ) -> float:
        """Estimate ensemble accuracy.

        If expert predictions and labels are available, use majority vote.
        Otherwise fall back to the arithmetic mean of individual accuracies.
        """
        if not kept:
            return 0.0

        # Try majority vote if predictions and labels are present
        if y_val is not None:
            preds_list = [e.predictions for e in kept if e.predictions is not None]
            if preds_list and len(preds_list) == len(kept):
                y = np.asarray(y_val).ravel()
                # Stack predictions and majority-vote
                stacked = np.column_stack([np.asarray(p).ravel() for p in preds_list])
                # Binary classification: threshold at 0.5 then majority
                binary = (stacked >= 0.5).astype(int)
                majority = (binary.sum(axis=1) > (len(kept) / 2.0)).astype(int)
                accuracy = float(np.mean(majority == y))
                return accuracy

        # Fallback: mean individual accuracy
        return float(np.mean([e.accuracy for e in kept]))

"""Refit trigger protocol and Bayesian implementation.

Monitors model performance via settlement events and recommends refit when
the posterior mean accuracy drops below a configurable threshold.

The ``RefitTrigger`` protocol allows different trigger implementations
(sports Elo, economics per-indicator) to share a common interface.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RefitRecommendation:
    """Recommendation to retrain a model."""

    domain: str
    model_name: str
    reason: str
    confidence: float  # 0-1
    n_observations: int
    accuracy_posterior: float  # Beta posterior mean
    triggered_at: datetime


@runtime_checkable
class RefitTrigger(Protocol):
    """Protocol for refit trigger implementations."""

    def on_settlement(self, event: SettlementEvent) -> None: ...

    def should_refit(self) -> bool: ...

    def get_recommendation(self) -> RefitRecommendation | None: ...

    def reset(self) -> None: ...


class BayesianRefitTrigger:
    """Beta(alpha, beta) posterior on model accuracy.

    Recommends refit when the posterior mean falls below
    ``accuracy_threshold`` with at least ``min_observations``.
    """

    def __init__(
        self,
        domain: str,
        model_name: str,
        accuracy_threshold: float = 0.52,
        min_observations: int = 15,
        prior_strength: float = 5.0,
        drift_detector: object | None = None,
        max_age_hours: int = 168,
    ) -> None:
        self.domain = domain
        self.model_name = model_name
        self._accuracy_threshold = accuracy_threshold
        self._min_observations = min_observations
        self._prior_strength = prior_strength
        self._drift_detector = drift_detector
        self._max_age_hours = max_age_hours
        self._alpha = prior_strength  # wins + prior
        self._beta = prior_strength  # losses + prior
        self._n_observations = 0
        self._created_at = datetime.now(UTC)

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        if event.domain != self.domain:
            return
        p_yes = event.prob_yes  # YES-space or skip (#1682)
        if p_yes is None:
            return
        # Count only SCORED observations: n_observations gates the refit
        # decision against min_observations, and a side-unknown row that cannot
        # move alpha/beta must not help clear that gate — the trigger would
        # reach "enough evidence" on rows that carried none.
        self._n_observations += 1
        predicted_yes = p_yes >= 0.5
        if predicted_yes == event.outcome:
            self._alpha += 1
        else:
            self._beta += 1

    # -- Trigger logic ----------------------------------------------------

    @property
    def posterior_mean(self) -> float:
        return self._alpha / (self._alpha + self._beta)

    def should_refit(self) -> bool:
        # Force refit if model exceeds max age (default 7 days)
        age_hours = (datetime.now(UTC) - self._created_at).total_seconds() / 3600
        if self._max_age_hours > 0 and age_hours >= self._max_age_hours:
            return True
        if self._n_observations < self._min_observations:
            return False
        if self.posterior_mean < self._accuracy_threshold:
            return True
        # Also trigger if an attached drift detector flags drift
        if self._drift_detector is not None:
            try:
                if self._drift_detector.is_drifting:  # type: ignore[attr-defined]
                    return True
            except AttributeError:
                pass
        return False

    def get_recommendation(self) -> RefitRecommendation | None:
        if not self.should_refit():
            return None
        reasons = []
        if self.posterior_mean < self._accuracy_threshold:
            reasons.append(
                f"accuracy posterior {self.posterior_mean:.3f} "
                f"< threshold {self._accuracy_threshold:.3f}"
            )
        if self._drift_detector is not None:
            try:
                if self._drift_detector.is_drifting:  # type: ignore[attr-defined]
                    reasons.append("calibration drift detected")
            except AttributeError:
                pass
        # Confidence: how far below threshold
        confidence = min(
            1.0,
            max(0.0, (self._accuracy_threshold - self.posterior_mean) * 10),
        )
        if self._drift_detector is not None:
            try:
                if self._drift_detector.is_drifting:  # type: ignore[attr-defined]
                    confidence = max(confidence, 0.7)
            except AttributeError:
                pass
        return RefitRecommendation(
            domain=self.domain,
            model_name=self.model_name,
            reason="; ".join(reasons),
            confidence=confidence,
            n_observations=self._n_observations,
            accuracy_posterior=self.posterior_mean,
            triggered_at=datetime.now(UTC),
        )

    def reset(self) -> None:
        self._alpha = self._prior_strength
        self._beta = self._prior_strength
        self._n_observations = 0

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "domain": self.domain,
            "model_name": self.model_name,
            "accuracy_threshold": self._accuracy_threshold,
            "min_observations": self._min_observations,
            "prior_strength": self._prior_strength,
            "alpha": self._alpha,
            "beta": self._beta,
            "n_observations": self._n_observations,
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> BayesianRefitTrigger:
        data = json.loads(path.read_text())
        trigger = cls(
            domain=data["domain"],
            model_name=data["model_name"],
            accuracy_threshold=data.get("accuracy_threshold", 0.52),
            min_observations=data.get("min_observations", 30),
            prior_strength=data.get("prior_strength", 5.0),
        )
        trigger._alpha = data["alpha"]
        trigger._beta = data["beta"]
        trigger._n_observations = data["n_observations"]
        return trigger


class ExecutionQualityRefitTrigger:
    """Refit trigger based on execution edge capture degradation.

    Wraps :class:`~sibyl.monitoring.execution_quality_trigger.ExecutionQualityTrigger`
    and adapts it to the :class:`RefitTrigger` protocol.  Settlement events
    that carry ``predicted_edge`` and ``captured_edge`` metadata are fed
    through; all others are ignored.
    """

    def __init__(
        self,
        domain: str,
        model_name: str,
        min_trades: int = 50,
        edge_capture_threshold: float = 0.3,
    ) -> None:
        from sibyl.monitoring.execution_quality_trigger import (
            ExecutionQualityTrigger,
        )

        self.domain = domain
        self.model_name = model_name
        self._trigger = ExecutionQualityTrigger(
            min_trades=min_trades,
            edge_capture_threshold=edge_capture_threshold,
        )

    def on_settlement(self, event: SettlementEvent) -> None:
        if event.domain != self.domain:
            return
        # Edge data may be attached as extra attributes or via a metadata dict
        meta = getattr(event, "metadata", None) or {}
        predicted = meta.get("predicted_edge") if isinstance(meta, dict) else None
        captured = meta.get("captured_edge") if isinstance(meta, dict) else None
        # Also check direct attributes (for subclasses / duck-typed events)
        if predicted is None:
            predicted = getattr(event, "predicted_edge", None)
        if captured is None:
            captured = getattr(event, "captured_edge", None)
        if predicted is None or captured is None:
            return
        self._trigger.record_trade(
            predicted_edge=float(predicted),
            captured_edge=float(captured),
        )

    def should_refit(self) -> bool:
        return self._trigger.should_retrain()

    def get_recommendation(self) -> RefitRecommendation | None:
        if not self.should_refit():
            return None
        return RefitRecommendation(
            domain=self.domain,
            model_name=self.model_name,
            reason=(
                f"edge capture ratio {self._trigger.edge_capture_ratio:.3f} "
                f"over {self._trigger.n_trades} trades"
            ),
            confidence=min(
                1.0,
                max(0.0, (0.3 - self._trigger.edge_capture_ratio) * 5),
            ),
            n_observations=self._trigger.n_trades,
            accuracy_posterior=self._trigger.edge_capture_ratio,
            triggered_at=datetime.now(UTC),
        )

    def reset(self) -> None:
        self._trigger.reset()

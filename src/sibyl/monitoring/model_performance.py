"""EXPERIMENTAL — NOT WIRED (2026-06-04).

ModelPerformanceMonitor is a SettlementBus subscriber that is never
``.subscribe()``-d. Its degradation/drift concern is already served by the live
ADWIN/PSI/conformal + ``calibration_audit`` + ``DriftGate`` stack. Note its
thresholds (min_accuracy 0.53, max_brier 0.22) are miscalibrated for the
IC-scored Equities v7 cross-sectional ranker. Do NOT wire it in without
re-verifying overlap with the live drift stack.

Model performance monitor — rolling accuracy and Brier score tracking.

Subscribes to the SettlementBus and tracks prediction quality over a
rolling window. Writes CRITICAL alerts when performance degrades below
configurable thresholds.

Usage:
    monitor = ModelPerformanceMonitor()
    bus.subscribe(monitor)  # SettlementSubscriber protocol

    # After settlements:
    print(monitor.rolling_accuracy)   # 0.0-1.0
    print(monitor.rolling_brier)      # 0.0-1.0 (lower is better)
    print(monitor.is_degraded)        # True if below threshold
"""

from __future__ import annotations

import json
import logging
import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass
class ModelPerformanceConfig:
    """Thresholds for model performance alerting."""

    # Rolling window size (number of settlements)
    window_size: int = 50
    # Minimum accuracy before alerting (below this = degraded)
    min_accuracy: float = 0.53  # WARNING at 53%, model losing edge
    # Maximum Brier score before alerting (0.25 = no skill / random chance)
    max_brier: float = 0.22  # Alert before reaching random-chance level
    # Minimum settlements before evaluating (cold start protection)
    min_observations: int = 20
    # Alert file path
    alert_path: str = "data/alerts.jsonl"


class ModelPerformanceMonitor:
    """Rolling window model performance tracker.

    Implements the SettlementSubscriber protocol so it can be
    wired directly into the SettlementBus.
    """

    def __init__(
        self,
        config: ModelPerformanceConfig | None = None,
    ) -> None:
        self._config = config or ModelPerformanceConfig()
        self._predictions: deque[float] = deque(
            maxlen=self._config.window_size,
        )
        self._outcomes: deque[int] = deque(
            maxlen=self._config.window_size,
        )
        self._alerted = False
        self._total_settlements = 0

    def on_settlement(self, event: SettlementEvent) -> None:
        """SettlementSubscriber protocol — called by the bus."""
        prob = event.predicted_prob
        outcome = 1 if event.outcome else 0

        # Skip if prediction is missing/invalid
        if prob is None or math.isnan(prob):
            return

        self._predictions.append(prob)
        self._outcomes.append(outcome)
        self._total_settlements += 1

        # Check for degradation after enough observations
        if len(self._predictions) >= self._config.min_observations:
            if self.is_degraded and not self._alerted:
                self._write_alert()
                self._alerted = True
                logger.critical(
                    "MODEL DEGRADED: accuracy=%.2f (min=%.2f), "
                    "brier=%.3f (max=%.3f) over %d settlements",
                    self.rolling_accuracy,
                    self._config.min_accuracy,
                    self.rolling_brier,
                    self._config.max_brier,
                    len(self._predictions),
                )
            elif not self.is_degraded and self._alerted:
                self._alerted = False
                logger.info(
                    "Model performance recovered: accuracy=%.2f, brier=%.3f",
                    self.rolling_accuracy,
                    self.rolling_brier,
                )

    @property
    def rolling_accuracy(self) -> float:
        """Fraction of correct directional predictions (prob>0.5 → YES, etc)."""
        if not self._predictions:
            return 0.0
        correct = 0
        for pred, outcome in zip(self._predictions, self._outcomes):
            predicted_yes = pred >= 0.5
            actual_yes = outcome == 1
            if predicted_yes == actual_yes:
                correct += 1
        return correct / len(self._predictions)

    @property
    def rolling_brier(self) -> float:
        """Brier score: mean(predicted_prob - outcome)^2. Lower is better."""
        if not self._predictions:
            return 1.0
        total = sum((p - o) ** 2 for p, o in zip(self._predictions, self._outcomes))
        return total / len(self._predictions)

    @property
    def is_degraded(self) -> bool:
        """True if model performance is below configured thresholds."""
        if len(self._predictions) < self._config.min_observations:
            return False
        return (
            self.rolling_accuracy < self._config.min_accuracy
            or self.rolling_brier > self._config.max_brier
        )

    @property
    def total_settlements(self) -> int:
        return self._total_settlements

    def stats(self) -> dict[str, object]:
        """Current performance statistics."""
        return {
            "total_settlements": self._total_settlements,
            "window_size": len(self._predictions),
            "rolling_accuracy": round(self.rolling_accuracy, 4),
            "rolling_brier": round(self.rolling_brier, 4),
            "is_degraded": self.is_degraded,
            "alerted": self._alerted,
        }

    def _write_alert(self) -> None:
        """Append degradation alert to JSONL file."""
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": "CRITICAL",
            "type": "model_degraded",
            "message": (
                f"Model accuracy {self.rolling_accuracy:.2f} below "
                f"threshold {self._config.min_accuracy:.2f}"
            ),
            "details": self.stats(),
        }
        try:
            path = Path(self._config.alert_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                f.write(json.dumps(entry) + "\n")
        except OSError:
            logger.debug("Alert write failed", exc_info=True)

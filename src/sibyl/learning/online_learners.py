"""Per-sample streaming residual learners (Phase 4a of stabilization plan).

The flywheel today retrains models batch-style on a daily/weekly cadence
(weekly walk-forward IC tournament for equities; nightly retrain for
crypto). Between retrains, models can't react to within-session signal.

This module adds a STREAMING residual layer that consumes settled
events one-at-a-time and learns the gap between the batch model's
prediction and realized outcome. The residual is small by design — the
batch model is already strong — but a competent residual learned on
fresh data captures recent regime drift the batch can't.

Architecture:
- ``StreamingResidualLearner`` is the abstract interface (partial_fit /
  predict / state_dict / load_state_dict). One instance per domain.
- ``RiverPassiveAggressiveLearner`` is the v1 concrete: river's
  PassiveAggressiveRegressor (no LR tuning). Wrapped in a mini-batch
  buffer (N=5) so per-event noise doesn't dominate.

What this module does NOT do:
- Decide whether to actually blend predictions into live trader output.
  That's the Phase 4b ``StreamingBlendGate`` — guardrails + warmup +
  abs-delta kill switch. The learner here learns freely; the gate
  decides if the operator sees the result.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# Mini-batch size: N=5 buffers ~1 trading-day of equity settlements
# (~5 fills/day) before flushing to partial_fit. Reduces noise from any
# single fill while keeping daily-cadence adaptation. Per-domain
# overridable.
DEFAULT_MINI_BATCH_N = 5


@dataclass
class LearnerStats:
    """Lightweight counters surfaced to the dashboard / lessons."""

    samples_seen: int = 0
    flushes: int = 0
    last_target: float | None = None
    last_pred: float | None = None
    domain: str = ""


class StreamingResidualLearner(ABC):
    """Abstract base for per-sample residual learners.

    Implementations wrap a streaming algorithm (river / vowpal-style)
    and expose a uniform interface so the upstream blending layer
    (Phase 4b) doesn't depend on the choice of algorithm.
    """

    def __init__(self, *, domain: str, mini_batch_n: int = DEFAULT_MINI_BATCH_N) -> None:
        self.domain = domain
        self.mini_batch_n = max(1, int(mini_batch_n))
        self.stats = LearnerStats(domain=domain)
        self._buffer: list[tuple[dict[str, float], float]] = []

    @abstractmethod
    def _partial_fit_batch(self, batch: list[tuple[dict[str, float], float]]) -> None:
        """Update model weights from a flushed mini-batch.

        Called by ``observe`` every ``mini_batch_n`` samples. Subclasses
        delegate to the underlying river/vowpal call.
        """

    @abstractmethod
    def _predict_one(self, features: dict[str, float]) -> float:
        """Return the residual prediction for a single feature vector."""

    @abstractmethod
    def state_dict(self) -> dict[str, Any]:
        """Return a JSON-safe snapshot of model weights for persistence."""

    @abstractmethod
    def load_state_dict(self, state: dict[str, Any]) -> None:
        """Restore model weights from a previous ``state_dict()``."""

    # ── Public API ──────────────────────────────────────────────────────

    def observe(self, features: dict[str, float], target: float) -> None:
        """Buffer one (features, target) sample. Flushes every mini_batch_n."""
        if not isinstance(features, dict) or not all(
            isinstance(v, (int, float)) for v in features.values()
        ):
            logger.warning("online_learner[%s]: dropping non-numeric features", self.domain)
            return
        try:
            target_f = float(target)
        except (TypeError, ValueError):
            logger.warning(
                "online_learner[%s]: dropping non-numeric target %r", self.domain, target
            )
            return
        self._buffer.append((dict(features), target_f))
        self.stats.samples_seen += 1
        self.stats.last_target = target_f
        if len(self._buffer) >= self.mini_batch_n:
            try:
                self._partial_fit_batch(self._buffer)
                self.stats.flushes += 1
            except Exception:  # noqa: BLE001 — never break upstream consumers
                logger.warning(
                    "online_learner[%s]: partial_fit_batch raised; dropping batch",
                    self.domain,
                    exc_info=True,
                )
            finally:
                self._buffer.clear()

    def predict(self, features: dict[str, float]) -> float:
        """Single-sample residual prediction. Returns 0.0 before first flush."""
        if self.stats.flushes == 0:
            return 0.0
        try:
            pred = float(self._predict_one(features))
        except Exception:  # noqa: BLE001
            logger.debug("online_learner[%s]: predict failed", self.domain, exc_info=True)
            return 0.0
        self.stats.last_pred = pred
        return pred


class RiverPassiveAggressiveLearner(StreamingResidualLearner):
    """River's PassiveAggressiveRegressor with mini-batch buffering.

    PassiveAggressive doesn't need a learning rate (per-sample step
    sized by hinge-loss violation), so it's the lowest-config river
    regressor for "just works" residual learning. Default ``C=0.01``
    keeps updates conservative — we're learning a residual, not a full
    target.
    """

    def __init__(
        self,
        *,
        domain: str,
        mini_batch_n: int = DEFAULT_MINI_BATCH_N,
        C: float = 0.05,
    ) -> None:
        super().__init__(domain=domain, mini_batch_n=mini_batch_n)
        # Lazy import keeps `import sibyl.learning.online_learners` cheap
        # for processes that don't actually instantiate a learner.
        from river import linear_model

        self._model = linear_model.PARegressor(C=C, mode=2)
        self._C = C

    def _partial_fit_batch(self, batch: list[tuple[dict[str, float], float]]) -> None:
        for features, target in batch:
            self._model.learn_one(features, target)

    def _predict_one(self, features: dict[str, float]) -> float:
        return float(self._model.predict_one(features))

    def state_dict(self) -> dict[str, Any]:
        # river PARegressor stores weights in `weights` defaultdict(float).
        # Casting to plain dict[str, float] gives us a JSON-safe blob.
        weights = {str(k): float(v) for k, v in dict(self._model.weights).items()}
        return {
            "algo": "PARegressor",
            "C": self._C,
            "intercept": float(getattr(self._model, "intercept", 0.0)),
            "weights": weights,
            "samples_seen": self.stats.samples_seen,
            "flushes": self.stats.flushes,
        }

    def load_state_dict(self, state: dict[str, Any]) -> None:
        weights = state.get("weights") or {}
        if not isinstance(weights, dict):
            raise ValueError("load_state_dict: weights must be a dict")
        # Plain-dict overwrite (avoids private river.utils.VectorDict
        # import per panel guidance — VectorDict is an internal type and
        # river may rename it). PARegressor's `weights` attribute accepts
        # any dict-like that supports __getitem__/__setitem__/.items() —
        # subsequent learn_one calls will resize / mutate in place.
        self._model.weights.clear()  # type: ignore[attr-defined]
        for k, v in weights.items():
            self._model.weights[str(k)] = float(v)  # type: ignore[index]
        try:
            self._model.intercept = float(state.get("intercept", 0.0))  # type: ignore[attr-defined]
        except (TypeError, ValueError):
            pass
        self.stats.samples_seen = int(state.get("samples_seen", 0))
        self.stats.flushes = int(state.get("flushes", 0))


__all__ = [
    "DEFAULT_MINI_BATCH_N",
    "LearnerStats",
    "RiverPassiveAggressiveLearner",
    "StreamingResidualLearner",
]

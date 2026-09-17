"""Bayesian calibration tracker — per-bucket Beta posteriors for online adjustment.

Each probability decile maintains an independent Beta(alpha, beta) posterior.
On each settlement, the relevant bucket's alpha (win) or beta (loss) is
incremented.  ``adjusted_prob`` returns the posterior mean once enough real
observations accumulate; below the threshold it returns the model's raw
probability unchanged.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from sibyl.atomic_io import atomic_write_text
from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


class BayesianCalibrationTracker:
    """Per-bucket Beta posteriors for online calibration adjustment."""

    def __init__(
        self,
        n_buckets: int = 10,
        prior_strength: float = 2.0,
        min_observations: int = 10,
    ) -> None:
        self.n_buckets = n_buckets
        self._prior_strength = prior_strength
        self._min_observations = min_observations
        self.buckets: dict[int, dict[str, float]] = {
            i: {"alpha": prior_strength, "beta": prior_strength} for i in range(n_buckets)
        }
        self.n_updates: int = 0

    @classmethod
    def from_observations(
        cls,
        probs: list[float],
        labels: list[int],
        **kwargs: float | int,
    ) -> BayesianCalibrationTracker:
        """Build a fresh tracker from ``(prob, label)`` pairs.

        The windowed-rebuild primitive for rolling recalibration: rather than
        accumulating forever (which would average stale regimes in), callers
        rebuild a fresh tracker from a recent window each refit, so it tracks
        base-rate drift. ``label`` is 1 (positive/YES) or 0. Raises ``ValueError``
        on length mismatch.

        Note: this buckets whatever ``prob`` the caller supplies. The crypto rolling
        refit passes the *recorded* prob (the static-calibrated value, or the
        pre-rolling ``calibrated_prob`` once promoted) — distinct from
        :meth:`on_settlement`, which buckets the raw settlement-bus
        ``predicted_prob``. That is by design: the rolling layer recalibrates the
        already-calibrated output, so bucketing must match what it adjusts.
        """
        tracker = cls(**kwargs)  # type: ignore[arg-type]
        for p, y in zip(probs, labels, strict=True):
            b = tracker._bucket_for(p)
            if y:
                tracker.buckets[b]["alpha"] += 1
            else:
                tracker.buckets[b]["beta"] += 1
            tracker.n_updates += 1
        return tracker

    # -- SettlementSubscriber protocol ------------------------------------

    def on_settlement(self, event: SettlementEvent) -> None:
        # YES-space or skip (#1682): pairing side-relative predicted_prob with a
        # YES-space outcome fed the recalibration layer corrupted evidence on
        # every NO trade — alpha/beta tallies landing in the wrong bucket sense.
        p_yes = event.prob_yes
        if p_yes is None:
            return
        bucket = self._bucket_for(p_yes)
        if event.outcome:
            self.buckets[bucket]["alpha"] += 1
        else:
            self.buckets[bucket]["beta"] += 1
        self.n_updates += 1

    # -- Inference --------------------------------------------------------

    def adjusted_prob(self, raw_prob: float) -> float:
        """Posterior mean for this bucket, or *raw_prob* if data is sparse."""
        bucket = self._bucket_for(raw_prob)
        a = self.buckets[bucket]["alpha"]
        b = self.buckets[bucket]["beta"]
        real_obs = (a - self._prior_strength) + (b - self._prior_strength)
        if real_obs < self._min_observations:
            return raw_prob
        return a / (a + b)

    # -- Metrics ----------------------------------------------------------

    def ece(self) -> float:
        """Expected Calibration Error across all buckets with observations.

        Compares the bucket's predicted probability midpoint against the
        empirical accuracy (fraction of positive outcomes in each bucket),
        weighted by sample count.
        """
        total_weight = 0.0
        weighted_error = 0.0
        for i, params in self.buckets.items():
            a, b = params["alpha"], params["beta"]
            n = a + b - 2 * self._prior_strength
            if n <= 0:
                continue
            bucket_midpoint = (i + 0.5) / self.n_buckets
            # Empirical accuracy: fraction of positive outcomes in this bucket
            empirical_acc = (a - self._prior_strength) / n
            weighted_error += n * abs(empirical_acc - bucket_midpoint)
            total_weight += n
        if total_weight == 0:
            return 0.0
        return weighted_error / total_weight

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "n_buckets": self.n_buckets,
            "prior_strength": self._prior_strength,
            "min_observations": self._min_observations,
            "buckets": {str(k): v for k, v in self.buckets.items()},
            "n_updates": self.n_updates,
        }
        atomic_write_text(path, json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> BayesianCalibrationTracker:
        data = json.loads(path.read_text())
        tracker = cls(
            n_buckets=data["n_buckets"],
            prior_strength=data["prior_strength"],
            min_observations=data.get("min_observations", 10),
        )
        tracker.buckets = {int(k): v for k, v in data["buckets"].items()}
        tracker.n_updates = data["n_updates"]
        return tracker

    # -- Internal ---------------------------------------------------------

    def _bucket_for(self, prob: float) -> int:
        # Clamp to [0, 1] to prevent KeyError on out-of-range probabilities
        # (e.g., float arithmetic producing -0.001 or 1.001).
        prob = max(0.0, min(1.0, prob))
        return min(int(prob * self.n_buckets), self.n_buckets - 1)

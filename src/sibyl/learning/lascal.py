"""LaSCal label-shift recalibration for prediction markets.

When the outcome distribution shifts between training (source) and
deployment (target) -- e.g., a crypto market moves from 50/50 to 70/30
bear -- model probabilities become miscalibrated.  LaSCal adjusts
predictions using Bayes' theorem with an estimated shifted class prior:

    P_t(Y=1|X) = P_s(Y=1|X) * (pi_t / pi_s) / Z

where Z normalises and pi_t is estimated via EMA of observed
market probabilities.

Reference:
    Lipton, Z., Wang, Y.-X. & Smola, A. (2018).
    "Detecting and Correcting for Label Shift with Black Box Predictors."
    ICML 2018.

Usage::

    from sibyl.learning.lascal import LaSCalConfig, LaSCalRecalibrator

    recal = LaSCalRecalibrator(LaSCalConfig(source_prior=0.5))

    # On each market observation, update target prior estimate
    recal.update_from_market(0.65)

    # Adjust model probability for label shift
    adjusted = recal.recalibrate(0.72)
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class LaSCalConfig:
    """Configuration for LaSCal label-shift recalibrator."""

    source_prior: float = 0.5  # Training-time class prior P(Y=1)
    ema_alpha: float = 0.05  # EMA smoothing for target prior update


class LaSCalRecalibrator:
    """Bayesian label-shift recalibrator.

    Adjusts model P(Y=1|X) for label shift between training (source)
    and deployment (target) via:

        P_t(Y=1|X) = P_s(Y=1|X) * (pi_t / pi_s) / Z

    where Z normalises and pi_t is the estimated target prior.

    The target prior is estimated via exponential moving average of
    observed market prices or settlement outcomes.
    """

    def __init__(self, config: LaSCalConfig | None = None) -> None:
        self._config = config or LaSCalConfig()
        self._target_prior = self._config.source_prior  # Start at source
        self._n_updates = 0

    @property
    def target_prior(self) -> float:
        """Current estimated target prior."""
        return self._target_prior

    @property
    def source_prior(self) -> float:
        """Training-time source prior."""
        return self._config.source_prior

    @property
    def n_updates(self) -> int:
        """Number of updates applied."""
        return self._n_updates

    def update(self, settlement_outcome: int) -> None:
        """Update target prior with a binary settlement outcome (0 or 1).

        Uses EMA: pi_t = alpha * outcome + (1 - alpha) * pi_t
        """
        alpha = self._config.ema_alpha
        self._target_prior = alpha * settlement_outcome + (1 - alpha) * self._target_prior
        self._n_updates += 1

    def update_from_market(self, market_prob: float) -> None:
        """Update target prior from an observed market probability.

        Uses the same EMA formula but with a continuous signal [0, 1]
        instead of a binary settlement.  This lets the recalibrator
        track market-implied class-prior shifts in real time.

        Args:
            market_prob: Market-implied probability in [0, 1].
        """
        alpha = self._config.ema_alpha
        self._target_prior = alpha * market_prob + (1 - alpha) * self._target_prior
        self._n_updates += 1

    def recalibrate(self, prob: float) -> float:
        """Adjust model probability for label shift.

        Returns *prob* adjusted for the estimated target prior.
        Identity when ``target_prior == source_prior``.
        """
        src = self._config.source_prior
        tgt = self._target_prior

        # Guard against degenerate priors
        if src < 1e-9 or (1 - src) < 1e-9:
            return prob
        if tgt < 1e-9 or (1 - tgt) < 1e-9:
            return prob

        ratio = tgt / src
        inv_ratio = (1 - tgt) / (1 - src)

        numerator = prob * ratio
        denominator = prob * ratio + (1 - prob) * inv_ratio

        if denominator < 1e-12:
            return prob

        adjusted = numerator / denominator
        return max(0.01, min(0.99, adjusted))

    def reset(self) -> None:
        """Reset target prior to source prior."""
        self._target_prior = self._config.source_prior
        self._n_updates = 0

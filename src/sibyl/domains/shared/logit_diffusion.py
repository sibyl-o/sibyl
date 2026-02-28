"""Logit jump-diffusion pricing for prediction market contracts.

Models log-odds of event probability as a jump-diffusion process:
    d(logit(p)) = sigma dW + J dN

where W is Brownian motion, N is a Poisson process with intensity lambda,
and J ~ N(mu_J, sigma_J^2) are jump sizes in logit space.

Reference: arXiv:2510.15205 "Toward Black-Scholes for Prediction Markets"
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from scipy.stats import norm


def _logit(p: float) -> float:
    p = max(1e-8, min(1 - 1e-8, p))
    return math.log(p / (1 - p))


def _sigmoid(x: float) -> float:
    if x > 500:
        return 1.0
    if x < -500:
        return 0.0
    return 1.0 / (1.0 + math.exp(-x))


@dataclass(frozen=True)
class LogitDiffusionParams:
    """Parameters for the logit jump-diffusion process."""

    sigma: float = 0.5
    jump_intensity: float = 0.1
    jump_mean_logit: float = 0.0
    jump_std_logit: float = 0.3

    def total_vol(self) -> float:
        """Total volatility including jump contribution."""
        jump_var = self.jump_intensity * (
            self.jump_mean_logit**2 + self.jump_std_logit**2
        )
        return math.sqrt(self.sigma**2 + jump_var)


class LogitDiffusionCalibrator:
    """EM algorithm to separate jumps from diffusion in price history.

    Classifies each log-odds increment as either:
    - Diffusion: |delta_logit| < threshold (Gaussian with variance sigma^2*dt)
    - Jump: |delta_logit| >= threshold (separate Gaussian)

    Threshold is set at 3*sigma*sqrt(dt) (99.7% of diffusion increments).
    """

    def __init__(self, n_iter: int = 20, threshold_z: float = 3.0) -> None:
        self._n_iter = n_iter
        self._threshold_z = threshold_z

    def fit(
        self,
        prices: list[float],
        dt: float = 1 / 24,
    ) -> LogitDiffusionParams:
        """Fit logit jump-diffusion to a time series of probabilities.

        Args:
            prices: Sequence of probabilities in (0, 1).
            dt: Time step between observations (in days). Default 1/24 = hourly.

        Returns:
            Calibrated LogitDiffusionParams.
        """
        if len(prices) < 10:
            return LogitDiffusionParams()

        logits = np.array([_logit(p) for p in prices])
        increments = np.diff(logits)

        sigma = float(np.std(increments) / math.sqrt(dt))
        if sigma < 1e-8:
            return LogitDiffusionParams(sigma=0.01)

        jump_intensity = 0.0
        jump_mean = 0.0
        jump_std = 0.3

        for _ in range(self._n_iter):
            threshold = self._threshold_z * sigma * math.sqrt(dt)
            is_jump = np.abs(increments) >= threshold
            diffusion_incs = increments[~is_jump]
            jump_incs = increments[is_jump]

            if len(diffusion_incs) > 1:
                sigma = float(np.std(diffusion_incs, ddof=1) / math.sqrt(dt))
                sigma = max(sigma, 1e-4)

            n_jumps = int(np.sum(is_jump))
            total_time = len(increments) * dt
            jump_intensity = n_jumps / total_time if total_time > 0 else 0.0

            if n_jumps >= 2:
                jump_mean = float(np.mean(jump_incs))
                jump_std = float(np.std(jump_incs, ddof=1))
            elif n_jumps == 1:
                jump_mean = float(jump_incs[0])
                jump_std = abs(jump_mean) * 0.5
            else:
                jump_mean = 0.0
                jump_std = 0.3

        return LogitDiffusionParams(
            sigma=sigma,
            jump_intensity=jump_intensity,
            jump_mean_logit=jump_mean,
            jump_std_logit=max(jump_std, 0.01),
        )


def implied_belief_vol(
    market_prob: float,
    strike_prob: float,
    ttl_hours: float,
) -> float:
    """Compute implied belief-volatility from market prices.

    Analogous to implied volatility in options: the sigma that makes the
    logit-space BS formula match the observed market price.

    Returns sigma in logit space, or NaN if unsolvable.
    """
    if ttl_hours <= 0:
        return float("nan")
    tau = ttl_hours / 24.0
    x = _logit(market_prob)
    k = _logit(strike_prob)

    target = max(abs(_sigmoid(x) - _sigmoid(k)), 0.001)
    sigma = 1.0

    for _ in range(50):
        sqrt_tau = math.sqrt(tau)
        d1 = (x - k + sigma**2 * tau / 2) / (sigma * sqrt_tau)
        d2 = d1 - sigma * sqrt_tau
        price = _sigmoid(x) * norm.cdf(d1) - _sigmoid(k) * norm.cdf(d2)
        vega = _sigmoid(x) * norm.pdf(d1) * sqrt_tau
        if abs(vega) < 1e-12:
            break
        sigma -= (price - target) / vega
        sigma = max(sigma, 0.001)
        if abs(price - target) < 1e-8:
            break

    return sigma


def first_passage_prob(
    current_prob: float,
    target_prob: float,
    sigma: float,
    ttl_hours: float,
) -> float:
    """Probability that the event probability reaches target before expiry.

    Uses the reflection principle for Brownian motion in logit space:
    P(max W_t >= b) = 2*Phi(-b/sqrt(T)) for b > 0.
    """
    if ttl_hours <= 0:
        return 0.0
    tau = ttl_hours / 24.0
    x = _logit(current_prob)
    b = _logit(target_prob)
    distance = abs(b - x)

    if sigma <= 0 or tau <= 0:
        return 0.0

    z = distance / (sigma * math.sqrt(tau))
    return float(2.0 * norm.cdf(-z))


def is_post_jump(
    prices: list[float],
    sigma: float,
    dt: float = 1 / 24,
    threshold_z: float = 3.0,
) -> bool:
    """Detect if the most recent price change was a jump.

    A jump is defined as |delta_logit| > threshold_z * sigma * sqrt(dt).
    """
    if len(prices) < 2:
        return False
    last_inc = abs(_logit(prices[-1]) - _logit(prices[-2]))
    threshold = threshold_z * sigma * math.sqrt(dt)
    return last_inc > threshold

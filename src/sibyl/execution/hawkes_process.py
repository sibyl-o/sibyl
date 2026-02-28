"""Hawkes self-exciting point process for order flow modeling.

Models clustered order arrivals where each event increases the probability
of subsequent events. The exponential kernel gives O(1) intensity updates:

    lambda(t) = mu + sum_i alpha * exp(-beta * (t - t_i))

Key metrics:
- branching_ratio = alpha/beta: endogeneity measure (0.6-0.8 typical in crypto)
- intensity: current event arrival rate (feeds FillProbabilityModel)

Reference: Bacry, Mastromatteo & Muzy 2015 "Hawkes Processes in Finance"
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class HawkesParams:
    """Parameters for exponential-kernel Hawkes process."""

    mu: float = 1.0
    alpha: float = 0.3
    beta: float = 1.0

    @property
    def branching_ratio(self) -> float:
        return self.alpha / self.beta if self.beta > 0 else float("inf")

    @property
    def is_stationary(self) -> bool:
        return self.branching_ratio < 1.0

    @property
    def steady_state_intensity(self) -> float:
        if not self.is_stationary:
            return float("inf")
        return self.mu / (1.0 - self.branching_ratio)


class HawkesEstimator:
    """O(1) recursive Hawkes intensity tracker + MLE fitter.

    Online usage::

        est = HawkesEstimator(params)
        est.update(t=event_time)
        lam = est.current_intensity(t=now)

    Offline fitting::

        est = HawkesEstimator.fit_mle(event_times, T=observation_window)
    """

    def __init__(self, params: HawkesParams | None = None) -> None:
        self._params = params or HawkesParams()
        self._A = 0.0
        self._last_t = 0.0
        self._n_events = 0

    @property
    def params(self) -> HawkesParams:
        return self._params

    def update(self, t: float) -> None:
        """Record an event at time t. O(1) via recursive kernel."""
        dt = t - self._last_t
        self._A = math.exp(-self._params.beta * dt) * (1.0 + self._A)
        self._last_t = t
        self._n_events += 1

    def current_intensity(self, t: float) -> float:
        """Compute intensity at time t without recording an event."""
        dt = t - self._last_t
        decayed_A = self._A * math.exp(-self._params.beta * dt)
        return self._params.mu + self._params.alpha * decayed_A

    def reset(self) -> None:
        self._A = 0.0
        self._last_t = 0.0
        self._n_events = 0

    @classmethod
    def fit_mle(
        cls,
        events: list[float],
        T: float,
        n_iter: int = 100,
    ) -> HawkesEstimator:
        """Fit Hawkes parameters via MLE (L-BFGS-B on log-likelihood).

        Args:
            events: Sorted event timestamps.
            T: End of observation window.
            n_iter: Max optimization iterations.

        Returns:
            HawkesEstimator with fitted params.
        """
        if len(events) < 5:
            mu = len(events) / T if T > 0 else 1.0
            return cls(HawkesParams(mu=max(mu, 0.01)))

        from scipy.optimize import minimize

        events_arr = np.array(events)
        n = len(events_arr)

        def neg_log_likelihood(theta: np.ndarray) -> float:
            mu, alpha, beta = theta
            if mu <= 0 or alpha < 0 or beta <= 0 or alpha >= beta:
                return 1e10

            A = np.zeros(n)
            for i in range(1, n):
                dt = events_arr[i] - events_arr[i - 1]
                A[i] = math.exp(-beta * dt) * (1.0 + A[i - 1])
            intensities = mu + alpha * A
            intensities = np.maximum(intensities, 1e-10)
            ll = float(np.sum(np.log(intensities)))
            ll -= mu * T
            for i in range(n):
                ll -= (alpha / beta) * (
                    1 - math.exp(-beta * (T - events_arr[i]))
                )
            return -ll  # type: ignore[no-any-return]

        x0 = np.array([n / T, 0.3, 1.0])
        bounds = [(1e-4, None), (0, None), (1e-4, None)]
        result = minimize(
            neg_log_likelihood,
            x0,
            method="L-BFGS-B",
            bounds=bounds,
            options={"maxiter": n_iter},
        )
        mu, alpha, beta = result.x
        if alpha >= beta:
            alpha = beta * 0.95
        return cls(
            HawkesParams(mu=float(mu), alpha=float(alpha), beta=float(beta))
        )

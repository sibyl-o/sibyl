"""Tests for Hawkes self-exciting point process."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.execution.hawkes_process import HawkesEstimator, HawkesParams


class TestHawkesParams:
    def test_branching_ratio(self):
        p = HawkesParams(mu=0.5, alpha=0.3, beta=1.0)
        assert abs(p.branching_ratio - 0.3) < 1e-10

    def test_is_stationary(self):
        assert HawkesParams(mu=0.5, alpha=0.3, beta=1.0).is_stationary
        assert not HawkesParams(mu=0.5, alpha=1.5, beta=1.0).is_stationary

    def test_steady_state_intensity(self):
        p = HawkesParams(mu=0.5, alpha=0.3, beta=1.0)
        assert abs(p.steady_state_intensity - 0.5 / 0.7) < 1e-6

    def test_steady_state_non_stationary(self):
        p = HawkesParams(mu=0.5, alpha=1.5, beta=1.0)
        assert p.steady_state_intensity == float("inf")

    def test_default_params(self):
        p = HawkesParams()
        assert p.mu > 0 and p.alpha >= 0 and p.beta > 0


class TestHawkesEstimator:
    def test_intensity_decays(self):
        """Intensity should decay towards mu without new events."""
        est = HawkesEstimator(HawkesParams(mu=1.0, alpha=0.5, beta=2.0))
        est.update(t=0.0)
        i1 = est.current_intensity(t=0.1)
        i2 = est.current_intensity(t=1.0)
        i3 = est.current_intensity(t=10.0)
        assert i1 > i2 > i3
        assert abs(i3 - 1.0) < 0.01

    def test_burst_increases_intensity(self):
        est = HawkesEstimator(HawkesParams(mu=1.0, alpha=0.5, beta=2.0))
        baseline = est.current_intensity(t=0.0)
        est.update(t=0.0)
        est.update(t=0.01)
        est.update(t=0.02)
        burst = est.current_intensity(t=0.03)
        assert burst > baseline * 2

    def test_reset(self):
        est = HawkesEstimator(HawkesParams(mu=1.0, alpha=0.5, beta=2.0))
        est.update(t=0.0)
        est.reset()
        assert abs(est.current_intensity(t=1.0) - 1.0) < 1e-10

    def test_baseline_intensity_without_events(self):
        est = HawkesEstimator(HawkesParams(mu=2.5, alpha=0.5, beta=2.0))
        assert abs(est.current_intensity(t=0.0) - 2.5) < 1e-10
        assert abs(est.current_intensity(t=100.0) - 2.5) < 1e-10

    def test_fit_mle_recovers_params(self):
        """MLE on synthetic Hawkes data should recover approximate params."""
        true = HawkesParams(mu=2.0, alpha=0.4, beta=1.0)
        rng = np.random.RandomState(42)
        events: list[float] = []
        t = 0.0
        T = 100.0
        while t < T:
            # Compute intensity from all past events
            intensity = true.mu
            for s in events:
                intensity += true.alpha * math.exp(-true.beta * (t - s))
            dt = rng.exponential(1.0 / max(intensity, 0.01))
            t += dt
            if t >= T:
                break
            events.append(t)

        fitted = HawkesEstimator.fit_mle(events, T=T)
        assert abs(fitted.params.mu - true.mu) / true.mu < 0.5
        assert abs(fitted.params.branching_ratio - 0.4) < 0.3

    def test_fit_mle_empty_events(self):
        fitted = HawkesEstimator.fit_mle([], T=100.0)
        assert fitted.params.mu > 0

    def test_fit_mle_few_events(self):
        fitted = HawkesEstimator.fit_mle([1.0, 2.0, 3.0], T=100.0)
        assert fitted.params.mu > 0

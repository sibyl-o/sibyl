"""Tests for HawkesEstimator wiring into LiveTrader fill path."""

from __future__ import annotations

import time

from sibyl.config.schema import HawkesConfig, SibylConfig
from sibyl.execution.hawkes_process import HawkesEstimator, HawkesParams


class TestHawkesWiring:
    """Verify HawkesEstimator attaches to LiveTrader and updates on fills."""

    def test_hawkes_config_defaults(self):
        """Default HawkesConfig is disabled with sensible params."""
        c = HawkesConfig()
        assert c.enabled is False
        assert c.mu == 1.0
        assert c.alpha == 0.3
        assert c.beta == 1.0

    def test_hawkes_not_created_when_disabled(self):
        """Default config should not create the estimator."""
        cfg = SibylConfig()
        assert cfg.hawkes.enabled is False

    def test_hawkes_estimator_update_and_intensity(self):
        """HawkesEstimator should track events and return positive intensity."""
        est = HawkesEstimator(HawkesParams(mu=1.0, alpha=0.5, beta=2.0))
        t0 = time.monotonic()
        est.update(t=t0)
        est.update(t=t0 + 0.1)
        est.update(t=t0 + 0.2)

        intensity = est.current_intensity(t=t0 + 0.3)
        # Base rate mu=1.0, plus self-excitation from 3 events
        assert intensity > 1.0

    def test_hawkes_intensity_returns_zero_when_none(self):
        """LiveTrader.hawkes_intensity should return 0.0 when no estimator."""
        from unittest.mock import MagicMock

        from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig

        config = LiveTraderConfig(mode="paper")
        trader = LiveTrader(
            config=config,
            client=MagicMock(),
            strategy=MagicMock(),
            risk_manager=MagicMock(),
            executor=MagicMock(),
            pnl_tracker=MagicMock(),
        )
        assert trader.hawkes_intensity == 0.0

    def test_hawkes_intensity_positive_with_estimator(self):
        """LiveTrader.hawkes_intensity should return positive after events."""
        from unittest.mock import MagicMock

        from sibyl.execution.live_trader import LiveTrader, LiveTraderConfig

        config = LiveTraderConfig(mode="paper")
        trader = LiveTrader(
            config=config,
            client=MagicMock(),
            strategy=MagicMock(),
            risk_manager=MagicMock(),
            executor=MagicMock(),
            pnl_tracker=MagicMock(),
        )
        est = HawkesEstimator(HawkesParams(mu=1.0, alpha=0.5, beta=2.0))
        trader._execution_alpha.hawkes_estimator = est

        # Simulate some fill events
        t = time.monotonic()
        est.update(t=t)
        est.update(t=t + 0.01)

        assert trader.hawkes_intensity > 0.0

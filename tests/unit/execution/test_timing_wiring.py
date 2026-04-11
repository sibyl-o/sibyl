"""Tests for ExecutionTimingAnalyzer wiring into LiveTrader."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.config.schema import ExecutionTimingConfig, SibylConfig
from sibyl.execution.execution_timing import ExecutionTimingAnalyzer


class TestTimingWiring:
    """Verify ExecutionTimingAnalyzer attaches and defers signals."""

    def test_timing_config_defaults(self):
        """Default config is disabled with sensible params."""
        c = ExecutionTimingConfig()
        assert c.enabled is False
        assert c.max_deferral_hours == 6
        assert c.liquidity_threshold == 0.3

    def test_timing_not_created_when_disabled(self):
        """Default SibylConfig should not have timing enabled."""
        cfg = SibylConfig()
        assert cfg.execution_timing.enabled is False

    def test_timing_analyzer_creation(self):
        """ExecutionTimingAnalyzer instantiates with config values."""
        analyzer = ExecutionTimingAnalyzer(max_deferral_hours=4, liquidity_threshold=0.5)
        assert analyzer._max_deferral == 4
        assert analyzer._liq_threshold == 0.5

    def test_timing_analyzer_no_defer_without_data(self):
        """Without fill data, analyzer should not defer (returns 0)."""
        analyzer = ExecutionTimingAnalyzer(max_deferral_hours=6)
        delay = analyzer.optimal_delay_hours(
            contract_type="crypto",
            current_hour=14,
            current_dow=2,
        )
        assert delay == 0  # No data → no deferral

    def test_timing_wiring_on_live_trader(self):
        """LiveTrader should accept timing_analyzer attribute."""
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
        assert trader._execution_alpha.timing_analyzer is None

        analyzer = ExecutionTimingAnalyzer()
        trader._execution_alpha.timing_analyzer = analyzer
        assert trader._execution_alpha.timing_analyzer is analyzer

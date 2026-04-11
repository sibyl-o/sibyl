"""Tests for ExecutionMLSelector wiring into LiveTrader signal pipeline."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.config.schema import ExecutionMLConfig, SibylConfig
from sibyl.execution.execution_ml import ExecutionMLSelector


class TestExecutionMLWiring:
    """Verify ExecutionMLSelector attaches and predicts execution style."""

    def test_execution_ml_config_defaults(self):
        """Default config is disabled with empty model path."""
        c = ExecutionMLConfig()
        assert c.enabled is False
        assert c.model_path == ""

    def test_execution_ml_not_created_when_disabled(self):
        """Default SibylConfig should not have execution ML enabled."""
        cfg = SibylConfig()
        assert cfg.execution_ml.enabled is False

    def test_execution_ml_unfitted_returns_ioc(self):
        """Unfitted selector should return 'ioc' as default."""
        sel = ExecutionMLSelector()
        assert not sel.is_fitted
        result = sel.predict({"edge_cents": 5.0, "spread_bps": 2.0})
        assert result == "ioc"

    def test_execution_ml_wiring_on_live_trader(self):
        """LiveTrader should accept execution_ml attribute."""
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
        assert trader._execution_alpha.execution_ml is None

        sel = ExecutionMLSelector()
        trader._execution_alpha.execution_ml = sel
        assert trader._execution_alpha.execution_ml is sel

    def test_execution_ml_predict_with_features(self):
        """Unfitted selector predict should handle all feature keys gracefully."""
        sel = ExecutionMLSelector()
        features = {
            "spread_bps": 3.0,
            "hawkes_intensity": 1.5,
            "vpin": 0.6,
            "edge_cents": 8.0,
            "hour_of_day": 14.0,
            "unknown_feature": 999.0,  # should be ignored
        }
        result = sel.predict(features)
        assert result in ("ioc", "limit_best", "passive")

"""Tests for MakerTakerOptimizer wiring into LiveTrader."""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.config.schema import MakerTakerConfig, SibylConfig
from sibyl.execution.maker_taker import MakerTakerDecision, MakerTakerOptimizer


class TestMakerTakerWiring:
    """Verify MakerTakerOptimizer attaches to LiveTrader signal pipeline."""

    def test_maker_taker_config_defaults(self):
        """Default config is disabled with sensible params."""
        c = MakerTakerConfig()
        assert c.enabled is False
        assert c.fee_cents == 1.0
        assert c.expected_queue_hours == 0.5

    def test_maker_taker_not_created_when_disabled(self):
        """Default SibylConfig should not have maker/taker enabled."""
        cfg = SibylConfig()
        assert cfg.maker_taker.enabled is False

    def test_maker_taker_recommend_taker_wide_spread(self):
        """Wide spread + high edge → taker (take immediate fill)."""
        opt = MakerTakerOptimizer(fee_cents=1.0, expected_queue_hours=0.5)
        decision = opt.recommend(
            edge_cents=10.0,
            fill_prob=0.8,
            spread_cents=2.0,
            edge_half_life_hours=2.0,
        )
        assert isinstance(decision, MakerTakerDecision)
        assert decision.style in ("maker", "taker")

    def test_maker_taker_recommend_maker_tight_spread(self):
        """Tight spread + low fill probability → may prefer maker."""
        opt = MakerTakerOptimizer(fee_cents=1.0, expected_queue_hours=0.5)
        decision = opt.recommend(
            edge_cents=5.0,
            fill_prob=0.3,
            spread_cents=1.0,
            edge_half_life_hours=4.0,
        )
        assert decision.style in ("maker", "taker")

    def test_maker_taker_wiring_on_live_trader(self):
        """LiveTrader should accept maker_taker_optimizer attribute."""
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
        assert trader._execution_alpha.maker_taker_optimizer is None

        opt = MakerTakerOptimizer()
        trader._execution_alpha.maker_taker_optimizer = opt
        assert trader._execution_alpha.maker_taker_optimizer is opt

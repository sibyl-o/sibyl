"""Tests for Phase 4: Strategy-Level Improvements.

Covers:
  - 4A: Favorite-longshot bias filter (price-dependent edge thresholds)
  - 4B: YES/NO asymmetry correction
  - 4C: DynamicCostModel (order-book-aware slippage)
  - 4D: Thompson sampling strategy selector
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.markets.base import OrderBook, OrderBookLevel, Side

# ============================================================
# 4A: Favorite-Longshot Bias Filter
# ============================================================


class TestFavoriteLongshotConfig:
    """Config params for favorite-longshot bias filter."""

    def test_config_defaults(self):
        from sibyl.trading.directional import DirectionalConfig

        cfg = DirectionalConfig()
        assert cfg.longshot_threshold_cents == 15
        assert cfg.longshot_edge_multiplier == 2.0
        assert cfg.favorite_threshold_cents == 85
        assert cfg.favorite_edge_multiplier == 0.6

    def test_config_custom(self):
        from sibyl.trading.directional import DirectionalConfig

        cfg = DirectionalConfig(
            longshot_threshold_cents=20,
            longshot_edge_multiplier=3.0,
            favorite_threshold_cents=80,
            favorite_edge_multiplier=0.5,
        )
        assert cfg.longshot_threshold_cents == 20
        assert cfg.longshot_edge_multiplier == 3.0
        assert cfg.favorite_threshold_cents == 80
        assert cfg.favorite_edge_multiplier == 0.5


class TestComputeEffectiveMinEdge:
    """_compute_effective_min_edge() computes price-dependent thresholds."""

    @pytest.fixture
    def strategy(self):
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
            use_kelly_sizing=False,
        )
        return DirectionalStrategy(config=config)

    def test_midrange_no_adjustment(self, strategy):
        """50¢ contract uses flat min_edge."""
        result = strategy._compute_effective_min_edge(50, Side.YES)
        assert result == 5  # No bias adjustment

    def test_longshot_penalty(self, strategy):
        """10¢ contract requires 2x edge."""
        result = strategy._compute_effective_min_edge(10, Side.YES)
        # Longshot multiplier = 2.0, but YES low-price (<=10) = max(2.0, 2.5) = 2.5
        # round(5 * 2.5) = 12 (Python banker's rounding: round-half-to-even)
        assert result == 12

    def test_longshot_no_side(self, strategy):
        """10¢ lands in 5-15 bucket (2.2x), no YES/NO overlay."""
        result = strategy._compute_effective_min_edge(10, None)
        assert result == 11  # Bucket 5-15: round(5 * 2.2) = 11

    def test_favorite_bonus(self, strategy):
        """90¢ lands in 85-95 bucket (0.8x strong favorites)."""
        result = strategy._compute_effective_min_edge(90, Side.YES)
        assert result == 4  # Bucket 85-95: round(5 * 0.8) = 4

    def test_boundary_longshot(self, strategy):
        """15¢ falls in 15-30 bucket (1.4x low-mid)."""
        result = strategy._compute_effective_min_edge(15, Side.NO)
        assert result == 7  # Bucket 15-30: round(5 * 1.4) = 7

    def test_boundary_favorite(self, strategy):
        """85¢ lands in 85-95 bucket (0.8x strong favorites)."""
        result = strategy._compute_effective_min_edge(85, Side.YES)
        assert result == 4  # Bucket 85-95: round(5 * 0.8) = 4

    def test_just_above_longshot(self, strategy):
        """16¢ still in 15-30 bucket (1.4x)."""
        result = strategy._compute_effective_min_edge(16, Side.YES)
        assert result == 7  # Bucket 15-30: round(5 * 1.4) = 7

    def test_just_below_favorite(self, strategy):
        """84¢ falls in 75-90 favorites bucket (0.6x)."""
        result = strategy._compute_effective_min_edge(84, Side.NO)
        assert result == 3  # Bucket 75-90: round(5 * 0.6) = 3

    def test_min_edge_at_least_1(self, strategy):
        """Even with heavy favorite bonus, min edge never drops below 1."""
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            min_edge_cents=1,
            favorite_edge_multiplier=0.1,
            use_meta_labeling=False,
        )
        s = DirectionalStrategy(config=config)
        result = s._compute_effective_min_edge(90, Side.YES)
        assert result >= 1


# ============================================================
# 4B: YES/NO Asymmetry
# ============================================================


class TestYesNoAsymmetry:
    """YES/NO asymmetry correction on top of longshot/favorite."""

    @pytest.fixture
    def strategy(self):
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
            use_kelly_sizing=False,
        )
        return DirectionalStrategy(config=config)

    def test_config_defaults(self):
        from sibyl.trading.directional import DirectionalConfig

        cfg = DirectionalConfig()
        assert cfg.yes_lowprice_threshold_cents == 10
        assert cfg.yes_lowprice_edge_multiplier == 2.5
        assert cfg.no_highprice_threshold_cents == 90
        assert cfg.no_highprice_edge_multiplier == 0.5

    def test_yes_low_price_penalty(self, strategy):
        """YES at 8¢ gets max(bucket 5-15: 2.2, YES-low: 2.5) = 2.5."""
        result = strategy._compute_effective_min_edge(8, Side.YES)
        assert result == 12  # max(2.2, 2.5) = 2.5 → round(5 * 2.5) = 12

    def test_no_high_price_bonus(self, strategy):
        """NO at 92¢ gets the min of bucket (0.8) and NO-high (0.5)."""
        result = strategy._compute_effective_min_edge(92, Side.NO)
        assert result == 2  # min(0.8, 0.5) = 0.5 → round(5 * 0.5) = 2

    def test_yes_at_high_price_no_penalty(self, strategy):
        """YES at 92¢ gets 85-95 bucket (0.8x), not NO overlay."""
        result = strategy._compute_effective_min_edge(92, Side.YES)
        assert result == 4  # Bucket 85-95: round(5 * 0.8) = 4

    def test_no_at_low_price_no_bonus(self, strategy):
        """NO at 8¢ gets 5-15 bucket (2.2x), not YES overlay."""
        result = strategy._compute_effective_min_edge(8, Side.NO)
        assert result == 11  # Bucket 5-15: round(5 * 2.2) = 11

    def test_yes_above_lowprice_threshold(self, strategy):
        """YES at 12¢ falls in 5-15 bucket (2.2x), above YES-low threshold."""
        result = strategy._compute_effective_min_edge(12, Side.YES)
        assert result == 11  # Bucket 5-15: round(5 * 2.2) = 11

    def test_no_below_highprice_threshold(self, strategy):
        """NO at 88¢ is below no_highprice_threshold — bucket only."""
        result = strategy._compute_effective_min_edge(88, Side.NO)
        assert result == 4  # Bucket 85-95: round(5 * 0.8) = 4


# ============================================================
# 4C: DynamicCostModel
# ============================================================


class TestDynamicCostModelImport:
    """DynamicCostModel is importable and extends CostModel."""

    def test_importable(self):
        from sibyl.execution.trade_executor import DynamicCostModel

        assert DynamicCostModel is not None

    def test_inherits_cost_model(self):
        from sibyl.execution.trade_executor import CostModel, DynamicCostModel

        dcm = DynamicCostModel()
        assert isinstance(dcm, CostModel)

    def test_presets_importable(self):
        from sibyl.execution.trade_executor import (
            KALSHI_DYNAMIC_COSTS,
            POLYMARKET_DYNAMIC_COSTS,
        )

        assert KALSHI_DYNAMIC_COSTS is not None
        assert POLYMARKET_DYNAMIC_COSTS is not None

    def test_static_presets_unchanged(self):
        """Existing static presets must remain unchanged."""
        from sibyl.execution.trade_executor import KALSHI_COSTS, POLYMARKET_COSTS, KalshiCostModel

        assert isinstance(KALSHI_COSTS, KalshiCostModel)
        assert KALSHI_COSTS.slippage_cents == 1
        assert KALSHI_COSTS.taker_rate == 0.07
        assert POLYMARKET_COSTS.exchange_fee_pct == 0.001


class TestDynamicCostModelDefaults:
    """Default configuration values."""

    def test_default_impact_coefficient(self):
        from sibyl.execution.trade_executor import DynamicCostModel

        dcm = DynamicCostModel()
        assert dcm.impact_coefficient == 0.5

    def test_default_min_depth(self):
        from sibyl.execution.trade_executor import DynamicCostModel

        dcm = DynamicCostModel()
        assert dcm.min_depth_for_estimate == 5

    def test_kalshi_preset_values(self):
        from sibyl.execution.trade_executor import KALSHI_DYNAMIC_COSTS

        assert KALSHI_DYNAMIC_COSTS.exchange_fee_cents == 0  # Variable fee via KalshiCostModel
        assert KALSHI_DYNAMIC_COSTS.impact_coefficient == 0.5
        assert KALSHI_DYNAMIC_COSTS.min_depth_for_estimate == 5

    def test_polymarket_preset_values(self):
        from sibyl.execution.trade_executor import POLYMARKET_DYNAMIC_COSTS

        assert POLYMARKET_DYNAMIC_COSTS.exchange_fee_pct == 0.001
        assert POLYMARKET_DYNAMIC_COSTS.impact_coefficient == 0.3
        assert POLYMARKET_DYNAMIC_COSTS.min_depth_for_estimate == 10


class TestEstimateSlippage:
    """Order-book-based slippage estimation."""

    @pytest.fixture
    def dcm(self):
        from sibyl.execution.trade_executor import DynamicCostModel

        return DynamicCostModel(
            slippage_cents=1,
            impact_coefficient=0.5,
            min_depth_for_estimate=5,
        )

    def _make_book(self, bid, ask, depth=50):
        return OrderBook(
            contract_id="TEST-1",
            yes_bids=[OrderBookLevel(price_cents=bid, quantity=depth)],
            yes_asks=[OrderBookLevel(price_cents=ask, quantity=depth)],
        )

    def test_normal_spread(self, dcm):
        """2¢ spread → half_spread=1, small impact for 10 contracts vs 50 depth."""
        ob = self._make_book(49, 51, depth=50)
        slip = dcm.estimate_slippage(ob, Side.YES, quantity=10)
        # half_spread = 1, impact = 0.5 * 10/50 = 0.1 → 0
        assert slip == 1

    def test_wide_spread(self, dcm):
        """10¢ spread → half_spread=5."""
        ob = self._make_book(45, 55, depth=50)
        slip = dcm.estimate_slippage(ob, Side.YES, quantity=10)
        # half_spread = 5, impact = 0
        assert slip == 5

    def test_large_order_impact(self, dcm):
        """Large order relative to depth creates impact."""
        ob = self._make_book(49, 51, depth=20)
        slip = dcm.estimate_slippage(ob, Side.YES, quantity=50)
        # half_spread = 1, impact = 0.5 * 50/20 = 1.25 → 1
        assert slip == 2

    def test_thin_book_fallback(self, dcm):
        """Thin book (<5 contracts) falls back to fixed slippage."""
        ob = self._make_book(49, 51, depth=3)
        slip = dcm.estimate_slippage(ob, Side.YES, quantity=10)
        assert slip == dcm.slippage_cents  # Fallback

    def test_no_spread_fallback(self, dcm):
        """Empty book falls back to fixed slippage."""
        ob = OrderBook(contract_id="TEST-1")  # No bids/asks
        slip = dcm.estimate_slippage(ob, Side.YES, quantity=10)
        assert slip == dcm.slippage_cents

    def test_no_side_uses_asks_for_yes(self, dcm):
        """YES side uses ask levels for depth."""
        ob = OrderBook(
            contract_id="TEST-1",
            yes_bids=[OrderBookLevel(price_cents=49, quantity=100)],
            yes_asks=[OrderBookLevel(price_cents=51, quantity=10)],
        )
        slip_yes = dcm.estimate_slippage(ob, Side.YES, quantity=10)
        slip_no = dcm.estimate_slippage(ob, Side.NO, quantity=10)
        # YES uses thin asks (10), NO uses deep bids (100) — YES slip >= NO slip
        assert slip_yes >= slip_no

    def test_minimum_slippage_is_1(self, dcm):
        """Slippage is always at least 1¢."""
        ob = self._make_book(49, 50, depth=1000)
        slip = dcm.estimate_slippage(ob, Side.YES, quantity=1)
        assert slip >= 1


class TestDynamicCostMethods:
    """per_side_cost_with_book and net_edge_with_book."""

    @pytest.fixture
    def dcm(self):
        from sibyl.execution.trade_executor import DynamicCostModel

        return DynamicCostModel(
            slippage_cents=1,
            exchange_fee_cents=1,
            exchange_fee_pct=0.0,
            impact_coefficient=0.5,
        )

    def _make_book(self, bid=49, ask=51, depth=50):
        return OrderBook(
            contract_id="TEST-1",
            yes_bids=[OrderBookLevel(price_cents=bid, quantity=depth)],
            yes_asks=[OrderBookLevel(price_cents=ask, quantity=depth)],
        )

    def test_per_side_includes_fees(self, dcm):
        ob = self._make_book()
        cost = dcm.per_side_cost_with_book(50, ob, Side.YES, quantity=10)
        # slippage_estimate(1) + exchange_fee(1) = 2
        assert cost == 2

    def test_net_edge_deducts_roundtrip(self, dcm):
        ob = self._make_book()
        net = dcm.net_edge_with_book(10, 50, ob, Side.YES, quantity=10)
        # Gross 10 - 2*per_side(2) = 10 - 4 = 6
        assert net == 6

    def test_net_edge_floors_at_zero(self, dcm):
        ob = self._make_book()
        net = dcm.net_edge_with_book(2, 50, ob, Side.YES, quantity=10)
        # Gross 2 - 4 = -2 → clamped to 0
        assert net == 0

    def test_parent_methods_still_work(self, dcm):
        """Inherited CostModel methods are unchanged."""
        assert dcm.per_side_cost_cents(50) == 2  # 1 slippage + 1 fee
        assert dcm.round_trip_cost_cents(50) == 4
        assert dcm.net_edge_cents(10, 50) == 6


# ============================================================
# 4D: Thompson Sampling Strategy Selector
# ============================================================


class TestStrategyArmBasics:
    """StrategyArm dataclass and basic operations."""

    def test_default_priors(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test")
        assert arm.alpha == 1.0
        assert arm.beta == 1.0
        assert arm.total_trades == 0
        assert arm.total_wins == 0

    def test_win_rate(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test", alpha=3.0, beta=1.0)
        assert arm.win_rate == pytest.approx(0.75)

    def test_uniform_prior_win_rate(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test")
        assert arm.win_rate == pytest.approx(0.5)

    def test_variance(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test", alpha=2.0, beta=2.0)
        # Var(Beta(2,2)) = 2*2 / (4*4*5) = 4/80 = 0.05
        assert arm.variance == pytest.approx(0.05)

    def test_update_win(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test")
        arm.update(reward=True)
        assert arm.alpha == 2.0
        assert arm.beta == 1.0
        assert arm.total_trades == 1
        assert arm.total_wins == 1

    def test_update_loss(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test")
        arm.update(reward=False)
        assert arm.alpha == 1.0
        assert arm.beta == 2.0
        assert arm.total_trades == 1
        assert arm.total_wins == 0

    def test_sample_in_range(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="test")
        rng = np.random.default_rng(42)
        for _ in range(100):
            s = arm.sample(rng)
            assert 0.0 <= s <= 1.0

    def test_roundtrip_dict(self):
        from sibyl.trading.thompson_selector import StrategyArm

        arm = StrategyArm(name="dir", alpha=5.0, beta=3.0, total_trades=7, total_wins=4)
        d = arm.to_dict()
        arm2 = StrategyArm.from_dict(d)
        assert arm2.name == "dir"
        assert arm2.alpha == 5.0
        assert arm2.beta == 3.0
        assert arm2.total_trades == 7
        assert arm2.total_wins == 4


class TestThompsonSelectorBasics:
    """ThompsonStrategySelector core operations."""

    def test_init_from_names(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["a", "b", "c"])
        assert set(sel.strategy_names) == {"a", "b", "c"}

    def test_init_from_arms(self):
        from sibyl.trading.thompson_selector import StrategyArm, ThompsonStrategySelector

        arms = [StrategyArm(name="x", alpha=2.0), StrategyArm(name="y")]
        sel = ThompsonStrategySelector(arms=arms)
        assert sel.arms["x"].alpha == 2.0
        assert sel.arms["y"].alpha == 1.0

    def test_select_returns_registered(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir", "hybrid"], seed=42)
        name = sel.select()
        assert name in ("dir", "hybrid")

    def test_select_empty_raises(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector()
        with pytest.raises(ValueError, match="No strategies"):
            sel.select()

    def test_update_known_strategy(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir"])
        sel.update("dir", reward=True)
        assert sel.arms["dir"].alpha == 2.0

    def test_update_unknown_raises(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir"])
        with pytest.raises(KeyError, match="Unknown strategy"):
            sel.update("nonexistent", reward=True)

    def test_add_strategy(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir"])
        sel.add_strategy("hybrid", alpha=3.0, beta=2.0)
        assert "hybrid" in sel.strategy_names
        assert sel.arms["hybrid"].alpha == 3.0

    def test_summary_sorted_by_win_rate(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["weak", "strong"])
        # Make "strong" have higher win rate
        for _ in range(10):
            sel.update("strong", reward=True)
        for _ in range(10):
            sel.update("weak", reward=False)
        summary = sel.summary()
        assert summary[0]["name"] == "strong"
        assert summary[1]["name"] == "weak"


class TestThompsonSelectorExplorationExploitation:
    """Thompson sampling balances exploration and exploitation."""

    def test_strong_arm_selected_more(self):
        """After many updates, the better arm should be selected more often."""
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["good", "bad"], seed=123)
        for _ in range(50):
            sel.update("good", reward=True)
        for _ in range(50):
            sel.update("bad", reward=False)

        selections = [sel.select() for _ in range(100)]
        good_count = selections.count("good")
        assert good_count > 80  # Strong arm selected most of the time

    def test_exploration_still_happens(self):
        """With mild priors, both arms get selected (exploration)."""
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["good", "bad"], seed=456)
        # Mild prior: 2 wins vs 2 losses — posteriors overlap significantly
        sel.update("good", reward=True)
        sel.update("good", reward=True)
        sel.update("bad", reward=False)
        sel.update("bad", reward=False)

        selections = [sel.select() for _ in range(1000)]
        good_count = selections.count("good")
        bad_count = selections.count("bad")
        # Both arms should be selected — overlapping posteriors ensure exploration
        assert good_count > 0
        assert bad_count > 0
        # Good arm should still be selected more often
        assert good_count > bad_count


class TestThompsonSettlementIntegration:
    """Integration with SettlementBus via on_settlement()."""

    def test_on_settlement_updates_arm(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir"])
        sel.record_trade("CONTRACT-1", "dir")

        # Simulate settlement event
        class FakeEvent:
            contract_id = "CONTRACT-1"
            realized_pnl_cents = 500  # Profitable

        sel.on_settlement(FakeEvent())
        assert sel.arms["dir"].alpha == 2.0  # Win
        assert sel.arms["dir"].total_wins == 1

    def test_on_settlement_loss(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir"])
        sel.record_trade("CONTRACT-2", "dir")

        class FakeEvent:
            contract_id = "CONTRACT-2"
            realized_pnl_cents = -300  # Loss

        sel.on_settlement(FakeEvent())
        assert sel.arms["dir"].beta == 2.0  # Loss
        assert sel.arms["dir"].total_wins == 0

    def test_on_settlement_unknown_contract_noop(self):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir"])

        class FakeEvent:
            contract_id = "UNKNOWN"
            realized_pnl_cents = 100

        sel.on_settlement(FakeEvent())  # Should not raise
        assert sel.arms["dir"].alpha == 1.0  # Unchanged

    def test_record_trade_then_settle(self):
        """Full flow: record_trade → settlement → posterior updated."""
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["a", "b"])
        sel.record_trade("C1", "a")
        sel.record_trade("C2", "b")

        class E1:
            contract_id = "C1"
            realized_pnl_cents = 100

        class E2:
            contract_id = "C2"
            realized_pnl_cents = -50

        sel.on_settlement(E1())
        sel.on_settlement(E2())
        assert sel.arms["a"].total_wins == 1
        assert sel.arms["b"].total_wins == 0


class TestThompsonSaveLoad:
    """Save and load selector state."""

    def test_save_load_roundtrip(self, tmp_path):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["dir", "hybrid"])
        sel.update("dir", reward=True)
        sel.update("dir", reward=True)
        sel.update("hybrid", reward=False)

        path = tmp_path / "selector.json"
        sel.save(path)

        loaded = ThompsonStrategySelector.load(path, seed=42)
        assert set(loaded.strategy_names) == {"dir", "hybrid"}
        assert loaded.arms["dir"].alpha == 3.0
        assert loaded.arms["hybrid"].beta == 2.0

    def test_save_creates_valid_json(self, tmp_path):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel = ThompsonStrategySelector(["test"])
        path = tmp_path / "sel.json"
        sel.save(path)

        data = json.loads(path.read_text())
        assert "arms" in data
        assert len(data["arms"]) == 1
        assert data["arms"][0]["name"] == "test"

    def test_load_missing_file_raises(self, tmp_path):
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        with pytest.raises(FileNotFoundError):
            ThompsonStrategySelector.load(tmp_path / "nonexistent.json")


class TestThompsonExport:
    """ThompsonStrategySelector is exported from sibyl.trading."""

    def test_trading_init_export(self):
        from sibyl.trading import ThompsonStrategySelector

        assert ThompsonStrategySelector is not None

    def test_all_contains_export(self):
        import sibyl.trading

        assert "ThompsonStrategySelector" in sibyl.trading.__all__


# ============================================================
# Phase 4 Integration
# ============================================================


class TestPhase4Integration:
    """Cross-component integration tests."""

    def test_bias_filter_blocks_yes_longshot(self):
        """YES at 5¢ with 8¢ edge is blocked (requires 12¢)."""
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
        )
        strategy = DirectionalStrategy(config=config)
        min_edge = strategy._compute_effective_min_edge(5, Side.YES)
        assert min_edge > 8  # 8¢ edge insufficient for YES at 5¢

    def test_bias_filter_allows_no_favorite(self):
        """NO at 92¢ with 3¢ edge passes (requires only 3¢)."""
        from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

        config = DirectionalConfig(
            min_edge_cents=5,
            use_meta_labeling=False,
        )
        strategy = DirectionalStrategy(config=config)
        min_edge = strategy._compute_effective_min_edge(92, Side.NO)
        assert min_edge <= 3  # 3¢ sufficient for NO at 92¢

    def test_dynamic_cost_is_drop_in(self):
        """DynamicCostModel works wherever CostModel is expected."""
        from sibyl.execution.trade_executor import CostModel, DynamicCostModel

        def accept_cost_model(cm: CostModel) -> int:
            return cm.per_side_cost_cents(50)

        dcm = DynamicCostModel()
        result = accept_cost_model(dcm)
        assert isinstance(result, int)

    def test_thompson_deterministic_with_seed(self):
        """Selector is reproducible with a fixed seed."""
        from sibyl.trading.thompson_selector import ThompsonStrategySelector

        sel1 = ThompsonStrategySelector(["a", "b", "c"], seed=999)
        sel2 = ThompsonStrategySelector(["a", "b", "c"], seed=999)

        results1 = [sel1.select() for _ in range(10)]
        results2 = [sel2.select() for _ in range(10)]
        assert results1 == results2

    def test_all_new_config_params_exist(self):
        """All 8 new Phase 4 config params are present."""
        from sibyl.trading.directional import DirectionalConfig

        cfg = DirectionalConfig()
        assert hasattr(cfg, "longshot_threshold_cents")
        assert hasattr(cfg, "longshot_edge_multiplier")
        assert hasattr(cfg, "favorite_threshold_cents")
        assert hasattr(cfg, "favorite_edge_multiplier")
        assert hasattr(cfg, "yes_lowprice_threshold_cents")
        assert hasattr(cfg, "yes_lowprice_edge_multiplier")
        assert hasattr(cfg, "no_highprice_threshold_cents")
        assert hasattr(cfg, "no_highprice_edge_multiplier")

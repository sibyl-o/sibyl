"""Tests for the pre-trade liquidity gate."""

from __future__ import annotations

from sibyl.markets.base import OrderBook, OrderBookLevel
from sibyl.risk.liquidity_gate import LiquidityConfig, LiquidityGate
from sibyl.trading.signal import Side, Signal


def _signal(contract_id: str = "KXBTC-260215-T95000", qty: int = 10) -> Signal:
    """Create a minimal test signal."""
    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=qty,
        price_cents=50,
        edge_cents=5,
        model_prob=0.55,
        confidence=0.7,
        strategy="test",
    )


def _orderbook(
    bid_price: int = 48,
    ask_price: int = 52,
    bid_qty: int = 100,
    ask_qty: int = 100,
) -> OrderBook:
    """Create a simple 1-level order book."""
    return OrderBook(
        contract_id="KXBTC-260215-T95000",
        yes_bids=[OrderBookLevel(price_cents=bid_price, quantity=bid_qty)],
        yes_asks=[OrderBookLevel(price_cents=ask_price, quantity=ask_qty)],
    )


class TestLiquidityGate:
    """Liquidity gate unit tests."""

    def test_no_orderbook_passes(self) -> None:
        """Without an order book, gate passes through."""
        gate = LiquidityGate()
        result = gate.check(_signal(), orderbook=None)
        assert result.approved
        assert result.reason == "no_orderbook"

    def test_tight_spread_passes(self) -> None:
        """Order book with tight spread (4% of mid 50) passes."""
        gate = LiquidityGate()
        ob = _orderbook(bid_price=49, ask_price=51, bid_qty=100, ask_qty=100)
        result = gate.check(_signal(), ob)
        assert result.approved
        assert result.reason == "liquid"
        assert result.spread_pct < 0.05
        assert not result.scaled

    def test_wide_spread_blocks(self) -> None:
        """Order book with wide spread (20% of mid) is blocked."""
        gate = LiquidityGate()
        ob = _orderbook(bid_price=40, ask_price=60)  # spread=20, mid=50, 40%
        result = gate.check(_signal(), ob)
        assert not result.approved
        assert "spread_too_wide" in result.reason

    def test_thin_book_blocks(self) -> None:
        """Order book with depth < min_depth_contracts is blocked."""
        gate = LiquidityGate()
        ob = _orderbook(bid_price=49, ask_price=51, bid_qty=5, ask_qty=5)
        result = gate.check(_signal(), ob)
        assert not result.approved
        assert "thin_book" in result.reason
        assert result.bid_depth == 5

    def test_moderate_spread_scales(self) -> None:
        """Order book with moderate spread (10%) scales down quantity."""
        gate = LiquidityGate()
        # spread=10, mid=50, 20% — wait, that's > max_spread. Let me make it moderate.
        # spread_threshold=8%, max=15%. So 10% spread = moderate zone.
        # bid=45, ask=55 → spread=10, mid=50, 20% → too wide.
        # bid=46, ask=54 → spread=8, mid=50, 16% → too wide.
        # Let me use custom config: max=0.20, scale_threshold=0.08
        config = LiquidityConfig(max_spread_pct=0.20, scale_threshold_pct=0.08)
        gate = LiquidityGate(config)
        ob = _orderbook(bid_price=45, ask_price=55)  # spread=10, mid=50, 20% → exactly at max
        # Actually 20% == max, so > 0.15 but == 0.20, let me adjust
        ob = _orderbook(bid_price=46, ask_price=54)  # spread=8, mid=50, 16% → > 8% < 20%
        result = gate.check(_signal(), ob)
        assert result.approved
        assert result.scaled
        assert result.scale == 0.5

    def test_config_thresholds_respected(self) -> None:
        """Custom config thresholds work correctly."""
        config = LiquidityConfig(
            max_spread_pct=0.10,
            min_depth_contracts=50,
            scale_threshold_pct=0.05,
            scale_factor=0.3,
        )
        gate = LiquidityGate(config)

        # 6% spread: should scale (between 5% and 10%)
        ob = _orderbook(bid_price=47, ask_price=53, bid_qty=100, ask_qty=100)
        # spread=6, mid=50, 12% → > max_spread_pct of 10% → blocked
        # Let me fix: bid=48, ask=51 → spread=3, mid=49.5, 6.06%
        ob = _orderbook(bid_price=48, ask_price=51, bid_qty=100, ask_qty=100)
        result = gate.check(_signal(), ob)
        assert result.approved
        assert result.scaled
        assert result.scale == 0.3

    def test_no_quotes_passes(self) -> None:
        """Order book with no bids/asks passes through."""
        ob = OrderBook(contract_id="TEST", yes_bids=[], yes_asks=[])
        gate = LiquidityGate()
        result = gate.check(_signal(), ob)
        assert result.approved
        assert result.reason == "no_quotes"

    def test_spread_pct_computed_correctly(self) -> None:
        """Spread percentage is correctly computed from bid/ask/mid."""
        gate = LiquidityGate()
        ob = _orderbook(bid_price=40, ask_price=60)  # spread=20, mid=50
        result = gate.check(_signal(), ob)
        assert abs(result.spread_pct - 0.4) < 0.001  # 20/50 = 0.4

    def test_zero_mid_blocks(self) -> None:
        """Zero mid price is blocked (degenerate order book)."""
        gate = LiquidityGate()
        ob = _orderbook(bid_price=0, ask_price=0)
        result = gate.check(_signal(), ob)
        assert not result.approved
        assert result.reason == "zero_mid_price"

    def test_disabled_gate_passes(self) -> None:
        """When enforce=False, gate always passes."""
        config = LiquidityConfig(enforce=False)
        gate = LiquidityGate(config)
        ob = _orderbook(bid_price=10, ask_price=90)  # terrible liquidity
        result = gate.check(_signal(), ob)
        assert result.approved
        assert result.reason == "liquidity_gate_disabled"


class TestRiskManagerLiquidity:
    """Integration: liquidity gate in risk manager pipeline."""

    def test_risk_manager_calls_liquidity(self) -> None:
        """RiskManager passes orderbook to liquidity gate."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=config)

        # Wide spread should block
        ob = _orderbook(bid_price=30, ask_price=70)  # 40/50 = 80% spread
        result = rm.check_signal(_signal(), orderbook=ob)
        assert not result.approved
        assert result.layer == "liquidity"

    def test_risk_manager_passes_no_orderbook(self) -> None:
        """Without orderbook, liquidity gate passes through."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=config)
        result = rm.check_signal(_signal())
        assert result.approved

    def test_liquidity_block_recorded(self) -> None:
        """Liquidity blocks are recorded in stats."""
        from sibyl.risk.risk_manager import RiskManager, RiskManagerConfig

        config = RiskManagerConfig(
            enforce_feature_health=False,
            enforce_kill_switch=False,
            enforce_position_limits=False,
            enforce_drift_gate=False,
            enforce_liquidity=True,
        )
        rm = RiskManager(bankroll_cents=100_000, config=config)

        ob = _orderbook(bid_price=30, ask_price=70)
        rm.check_signal(_signal(), orderbook=ob)

        status = rm.status()
        assert status["stats"]["blocked"] == 1
        assert "liquidity" in status["stats"]["blocks_by_layer"]

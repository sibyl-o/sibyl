"""Tests for the LOB replay engine."""

from __future__ import annotations

import pytest

from sibyl.execution.lob_replay import (
    LOBReplayConfig,
    LOBReplayEngine,
    LOBSnapshot,
    ReplayResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


_DEFAULT_BIDS = [(99.0, 10.0), (98.0, 20.0), (97.0, 30.0)]
_DEFAULT_ASKS = [(101.0, 10.0), (102.0, 20.0), (103.0, 30.0)]


def _snap(
    ts: float = 1.0,
    bids: list[tuple[float, float]] | None = None,
    asks: list[tuple[float, float]] | None = None,
    last_price: float = 100.0,
    last_size: float = 1.0,
) -> LOBSnapshot:
    """Build a snapshot with sensible defaults.

    Pass ``bids=[]`` or ``asks=[]`` explicitly to get an empty side.
    """
    return LOBSnapshot(
        timestamp=ts,
        bids=_DEFAULT_BIDS if bids is None else bids,
        asks=_DEFAULT_ASKS if asks is None else asks,
        last_trade_price=last_price,
        last_trade_size=last_size,
    )


def _order(
    side: str = "buy",
    order_type: str = "market",
    price: float = 0.0,
    size: float = 5.0,
    ts: float = 0.0,
) -> dict:
    return {
        "side": side,
        "type": order_type,
        "price": price,
        "size": size,
        "timestamp": ts,
    }


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestLOBReplayConfig:
    """LOBReplayConfig validation and defaults."""

    def test_defaults(self) -> None:
        cfg = LOBReplayConfig()
        assert cfg.tick_size == 0.01
        assert cfg.max_depth == 10
        assert cfg.latency_ms == 50.0
        assert cfg.fill_model == "pro_rata"

    def test_invalid_fill_model_raises(self) -> None:
        with pytest.raises(ValueError, match="fill_model"):
            LOBReplayConfig(fill_model="random")

    def test_invalid_max_depth_raises(self) -> None:
        with pytest.raises(ValueError, match="max_depth"):
            LOBReplayConfig(max_depth=0)

    def test_negative_latency_raises(self) -> None:
        with pytest.raises(ValueError, match="latency_ms"):
            LOBReplayConfig(latency_ms=-1.0)

    def test_fifo_fill_model_accepted(self) -> None:
        cfg = LOBReplayConfig(fill_model="fifo")
        assert cfg.fill_model == "fifo"

    def test_time_priority_fill_model_accepted(self) -> None:
        cfg = LOBReplayConfig(fill_model="time_priority")
        assert cfg.fill_model == "time_priority"


# ---------------------------------------------------------------------------
# load_snapshots
# ---------------------------------------------------------------------------


class TestLoadSnapshots:
    """LOBReplayEngine.load_snapshots."""

    def test_creates_snapshot_objects(self) -> None:
        engine = LOBReplayEngine()
        raw = [
            {
                "timestamp": 2.0,
                "bids": [[99, 10]],
                "asks": [[101, 10]],
                "last_trade_price": 100.0,
                "last_trade_size": 1.0,
            },
            {
                "timestamp": 1.0,
                "bids": [[98, 5]],
                "asks": [[102, 5]],
                "last_trade_price": 100.0,
                "last_trade_size": 2.0,
            },
        ]
        snaps = engine.load_snapshots(raw)
        assert len(snaps) == 2
        assert all(isinstance(s, LOBSnapshot) for s in snaps)

    def test_sorted_by_timestamp(self) -> None:
        engine = LOBReplayEngine()
        raw = [
            {
                "timestamp": 3.0,
                "bids": [],
                "asks": [],
                "last_trade_price": 0.0,
                "last_trade_size": 0.0,
            },
            {
                "timestamp": 1.0,
                "bids": [],
                "asks": [],
                "last_trade_price": 0.0,
                "last_trade_size": 0.0,
            },
        ]
        snaps = engine.load_snapshots(raw)
        assert snaps[0].timestamp == 1.0
        assert snaps[1].timestamp == 3.0

    def test_empty_list(self) -> None:
        engine = LOBReplayEngine()
        assert engine.load_snapshots([]) == []


# ---------------------------------------------------------------------------
# Market order fills
# ---------------------------------------------------------------------------


class TestMarketOrderFills:
    """Market orders fill at best available price."""

    def test_buy_market_fills_at_best_ask(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap()
        fill = engine.simulate_fill(snap, _order(side="buy", size=5.0))
        assert fill is not None
        assert fill["price"] == 101.0
        assert fill["size"] == 5.0
        assert fill["side"] == "buy"

    def test_sell_market_fills_at_best_bid(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap()
        fill = engine.simulate_fill(snap, _order(side="sell", size=5.0))
        assert fill is not None
        assert fill["price"] == 99.0
        assert fill["size"] == 5.0
        assert fill["side"] == "sell"

    def test_market_order_walks_book(self) -> None:
        """Large market order eats through multiple levels."""
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        # asks: 101@10, 102@20
        snap = _snap()
        fill = engine.simulate_fill(snap, _order(side="buy", size=15.0))
        assert fill is not None
        assert fill["size"] == 15.0
        # VWAP: (10*101 + 5*102) / 15 = 1520/15 ≈ 101.333
        assert fill["price"] == pytest.approx(1520.0 / 15.0, abs=1e-6)

    def test_market_order_no_asks(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap(asks=[])
        fill = engine.simulate_fill(snap, _order(side="buy", size=5.0))
        assert fill is None

    def test_market_order_no_bids(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap(bids=[])
        fill = engine.simulate_fill(snap, _order(side="sell", size=5.0))
        assert fill is None


# ---------------------------------------------------------------------------
# Limit order fills
# ---------------------------------------------------------------------------


class TestLimitOrderFills:
    """Limit orders fill when price crosses."""

    def test_buy_limit_fills_when_ask_below_limit(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap(asks=[(100.0, 10.0)])
        order = _order(side="buy", order_type="limit", price=100.5, size=5.0)
        fill = engine.simulate_fill(snap, order)
        assert fill is not None
        assert fill["price"] == 100.0
        assert fill["size"] == 5.0

    def test_buy_limit_no_fill_when_ask_above_limit(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap(asks=[(105.0, 10.0)])
        order = _order(side="buy", order_type="limit", price=100.0, size=5.0)
        fill = engine.simulate_fill(snap, order)
        assert fill is None

    def test_sell_limit_fills_when_bid_above_limit(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap(bids=[(100.0, 10.0)])
        order = _order(side="sell", order_type="limit", price=99.5, size=5.0)
        fill = engine.simulate_fill(snap, order)
        assert fill is not None
        assert fill["price"] == 100.0
        assert fill["size"] == 5.0

    def test_sell_limit_no_fill_when_bid_below_limit(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snap = _snap(bids=[(95.0, 10.0)])
        order = _order(side="sell", order_type="limit", price=100.0, size=5.0)
        fill = engine.simulate_fill(snap, order)
        assert fill is None

    def test_limit_order_partial_fill(self) -> None:
        """Limit order requesting more than available at price level."""
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        # Only 3 available at 100
        snap = _snap(asks=[(100.0, 3.0)])
        order = _order(side="buy", order_type="limit", price=100.0, size=10.0)
        fill = engine.simulate_fill(snap, order)
        assert fill is not None
        assert fill["size"] == 3.0


# ---------------------------------------------------------------------------
# Slippage
# ---------------------------------------------------------------------------


class TestSlippage:
    """Slippage computation."""

    def test_buy_slippage_positive_when_above_mid(self) -> None:
        engine = LOBReplayEngine()
        # mid = 100, fill at 101 → positive slippage
        slip = engine._compute_slippage(101.0, 100.0, "buy")
        assert slip == pytest.approx(100.0)  # 100 bps

    def test_sell_slippage_positive_when_below_mid(self) -> None:
        engine = LOBReplayEngine()
        # mid = 100, fill at 99 → positive slippage
        slip = engine._compute_slippage(99.0, 100.0, "sell")
        assert slip == pytest.approx(100.0)

    def test_zero_mid_returns_zero(self) -> None:
        engine = LOBReplayEngine()
        assert engine._compute_slippage(50.0, 0.0, "buy") == 0.0

    def test_fill_at_mid_zero_slippage(self) -> None:
        engine = LOBReplayEngine()
        assert engine._compute_slippage(100.0, 100.0, "buy") == 0.0
        assert engine._compute_slippage(100.0, 100.0, "sell") == 0.0


# ---------------------------------------------------------------------------
# VWAP
# ---------------------------------------------------------------------------


class TestVWAP:
    """VWAP calculation."""

    def test_single_fill(self) -> None:
        fills = [{"price": 100.0, "size": 10.0}]
        assert LOBReplayEngine._compute_vwap(fills) == 100.0

    def test_multiple_fills(self) -> None:
        fills = [
            {"price": 100.0, "size": 10.0},
            {"price": 102.0, "size": 10.0},
        ]
        assert LOBReplayEngine._compute_vwap(fills) == pytest.approx(101.0)

    def test_empty_fills(self) -> None:
        assert LOBReplayEngine._compute_vwap([]) == 0.0

    def test_size_weighted(self) -> None:
        fills = [
            {"price": 100.0, "size": 30.0},
            {"price": 110.0, "size": 10.0},
        ]
        # (100*30 + 110*10) / 40 = 4100/40 = 102.5
        assert LOBReplayEngine._compute_vwap(fills) == pytest.approx(102.5)


# ---------------------------------------------------------------------------
# Implementation shortfall
# ---------------------------------------------------------------------------


class TestImplementationShortfall:
    """Implementation shortfall in bps."""

    def test_positive_shortfall(self) -> None:
        fills = [{"price": 101.0, "size": 10.0}]
        # decision = 100, exec = 101 → (101-100)/100 * 10000 = 100 bps
        is_bps = LOBReplayEngine._compute_implementation_shortfall(100.0, fills)
        assert is_bps == pytest.approx(100.0)

    def test_no_fills_zero(self) -> None:
        assert LOBReplayEngine._compute_implementation_shortfall(100.0, []) == 0.0

    def test_zero_decision_price(self) -> None:
        fills = [{"price": 50.0, "size": 1.0}]
        assert LOBReplayEngine._compute_implementation_shortfall(0.0, fills) == 0.0


# ---------------------------------------------------------------------------
# Fill rate
# ---------------------------------------------------------------------------


class TestFillRate:
    """Fill rate = filled_orders / total_orders."""

    def test_all_filled(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [_snap(ts=1.0)]
        orders = [_order(side="buy", size=1.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 1.0

    def test_none_filled(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [_snap(ts=1.0, asks=[])]
        orders = [_order(side="buy", size=1.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 0.0

    def test_partial_fill_rate(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [_snap(ts=1.0)]
        orders = [
            _order(side="buy", size=1.0, ts=0.0),  # fills
            _order(side="buy", order_type="limit", price=50.0, size=1.0, ts=0.0),  # no fill
        ]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Latency
# ---------------------------------------------------------------------------


class TestLatency:
    """Latency delays fill eligibility."""

    def test_latency_delays_fill(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=100.0))
        # Order at t=0, snapshot at t=0.05 — latency = 0.1s, so not eligible.
        snaps = [_snap(ts=0.05)]
        orders = [_order(side="buy", size=1.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 0.0

    def test_fill_after_latency(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=100.0))
        # Order at t=0, snapshot at t=0.2 — latency = 0.1s, eligible.
        snaps = [_snap(ts=0.2)]
        orders = [_order(side="buy", size=1.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 1.0

    def test_zero_latency(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [_snap(ts=0.0)]
        orders = [_order(side="buy", size=1.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 1.0


# ---------------------------------------------------------------------------
# Market quality metrics
# ---------------------------------------------------------------------------


class TestMarketQualityMetrics:
    """market_quality_metrics returns spread, depth, imbalance, volatility."""

    def test_basic_metrics(self) -> None:
        engine = LOBReplayEngine()
        snaps = [
            _snap(ts=1.0, bids=[(99.0, 10.0)], asks=[(101.0, 10.0)]),
            _snap(ts=2.0, bids=[(99.0, 10.0)], asks=[(101.0, 10.0)]),
        ]
        m = engine.market_quality_metrics(snaps)
        assert m["spread"] == pytest.approx(2.0)
        assert m["depth"] == pytest.approx(20.0)
        assert m["imbalance"] == pytest.approx(0.0)
        assert m["volatility"] == pytest.approx(0.0)

    def test_imbalance_positive_when_bids_dominate(self) -> None:
        engine = LOBReplayEngine()
        snaps = [_snap(bids=[(99.0, 30.0)], asks=[(101.0, 10.0)])]
        m = engine.market_quality_metrics(snaps)
        assert m["imbalance"] > 0

    def test_imbalance_negative_when_asks_dominate(self) -> None:
        engine = LOBReplayEngine()
        snaps = [_snap(bids=[(99.0, 10.0)], asks=[(101.0, 30.0)])]
        m = engine.market_quality_metrics(snaps)
        assert m["imbalance"] < 0

    def test_empty_snapshots(self) -> None:
        engine = LOBReplayEngine()
        m = engine.market_quality_metrics([])
        assert m["spread"] == 0.0
        assert m["depth"] == 0.0
        assert m["imbalance"] == 0.0
        assert m["volatility"] == 0.0

    def test_volatility_nonzero_with_price_movement(self) -> None:
        engine = LOBReplayEngine()
        snaps = [
            _snap(ts=1.0, bids=[(99.0, 10.0)], asks=[(101.0, 10.0)]),  # mid=100
            _snap(ts=2.0, bids=[(100.0, 10.0)], asks=[(110.0, 10.0)]),  # mid=105
            _snap(ts=3.0, bids=[(95.0, 10.0)], asks=[(105.0, 10.0)]),  # mid=100
        ]
        m = engine.market_quality_metrics(snaps)
        assert m["volatility"] > 0.0


# ---------------------------------------------------------------------------
# Empty / edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    """Empty inputs and boundary conditions."""

    def test_empty_snapshots_replay(self) -> None:
        engine = LOBReplayEngine()
        result = engine.replay([], [_order()])
        assert result.n_snapshots == 0
        assert result.fills == []
        assert result.fill_rate == 0.0

    def test_empty_orders_replay(self) -> None:
        engine = LOBReplayEngine()
        result = engine.replay([_snap()], [])
        assert result.n_snapshots == 1
        assert result.fill_rate == 0.0

    def test_single_snapshot_single_order(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [_snap(ts=1.0)]
        orders = [_order(side="buy", size=2.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.n_snapshots == 1
        assert len(result.fills) == 1
        assert result.fill_rate == 1.0
        assert result.vwap == 101.0  # best ask

    def test_replay_result_defaults(self) -> None:
        r = ReplayResult(n_snapshots=0)
        assert r.fills == []
        assert r.vwap == 0.0
        assert r.implementation_shortfall == 0.0
        assert r.fill_rate == 0.0

    def test_mid_price_fallback_to_last_trade(self) -> None:
        snap = _snap(bids=[], asks=[], last_price=42.0)
        assert LOBReplayEngine._mid_price(snap) == 42.0

    def test_config_accessible(self) -> None:
        cfg = LOBReplayConfig(latency_ms=25.0)
        engine = LOBReplayEngine(cfg)
        assert engine.config is cfg


# ---------------------------------------------------------------------------
# Multi-snapshot replay integration
# ---------------------------------------------------------------------------


class TestReplayIntegration:
    """End-to-end replay across multiple snapshots."""

    def test_order_fills_on_later_snapshot(self) -> None:
        """Order arrives after first snapshot, fills on second."""
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [
            _snap(ts=1.0, asks=[(105.0, 10.0)]),
            _snap(ts=2.0, asks=[(99.0, 10.0)]),
        ]
        # Limit buy at 100 — doesn't fill at t=1 (ask=105), fills at t=2 (ask=99).
        orders = [_order(side="buy", order_type="limit", price=100.0, size=5.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 1.0
        assert len(result.fills) == 1
        assert result.fills[0]["timestamp"] == 2.0

    def test_multiple_orders(self) -> None:
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        snaps = [_snap(ts=1.0)]
        orders = [
            _order(side="buy", size=2.0, ts=0.0),
            _order(side="sell", size=3.0, ts=0.0),
        ]
        result = engine.replay(snaps, orders)
        assert result.fill_rate == 1.0
        assert len(result.fills) == 2

    def test_implementation_shortfall_in_replay(self) -> None:
        """Implementation shortfall computed from first snapshot mid."""
        engine = LOBReplayEngine(LOBReplayConfig(latency_ms=0.0))
        # Mid = (99+101)/2 = 100.  Buy fills at 101.
        snaps = [_snap(ts=1.0)]
        orders = [_order(side="buy", size=5.0, ts=0.0)]
        result = engine.replay(snaps, orders)
        # (101 - 100) / 100 * 10000 = 100 bps
        assert result.implementation_shortfall == pytest.approx(100.0)

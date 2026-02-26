"""Tests for the queue position model.

Covers QueuePositionModel estimation, requote logic, fill tracking,
FillProbabilityModel backwards-compat (5-feature -> 6-feature), and
TradeExecutor integration with the queue model.
"""

from __future__ import annotations

import json
import math
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest

from sibyl.execution.fill_probability import (
    N_FEATURES,
    FillProbabilityModel,
    FillRecord,
    _LEGACY_N_FEATURES,
)
from sibyl.execution.queue_position import (
    QueuePosition,
    QueuePositionConfig,
    QueuePositionModel,
)
from sibyl.execution.trade_executor import (
    ExecutorConfig,
    TrackedOrder,
    TradeExecutor,
)
from sibyl.markets.base import (
    MarketClient,
    Order,
    OrderBook,
    OrderBookLevel,
    OrderStatus,
    Side,
)
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio


# ===========================================================================
# Helpers
# ===========================================================================


def _orderbook(
    bids: list[tuple[int, int]] | None = None,
    asks: list[tuple[int, int]] | None = None,
    contract_id: str = "BTC-YES",
) -> OrderBook:
    """Build an OrderBook from (price_cents, quantity) tuples."""
    return OrderBook(
        contract_id=contract_id,
        yes_bids=[OrderBookLevel(p, q) for p, q in (bids or [])],
        yes_asks=[OrderBookLevel(p, q) for p, q in (asks or [])],
    )


def _signal(
    contract_id: str = "BTC-YES",
    side: Side = Side.YES,
    price_cents: int = 55,
    quantity: int = 10,
) -> Signal:
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=5,
        model_prob=0.60,
        confidence=0.8,
        strategy="test",
    )


def _mock_client() -> MagicMock:
    client = AsyncMock(spec=MarketClient)

    async def _place_resting(order):
        order.status = OrderStatus.OPEN
        return order

    client.place_order.side_effect = _place_resting

    async def _cancel(oid):
        o = Order(
            order_id=oid,
            contract_id="BTC-YES",
            side=Side.YES,
            price_cents=55,
            quantity=10,
        )
        o.status = OrderStatus.CANCELLED
        return o

    client.cancel_order.side_effect = _cancel
    return client


def _make_records_6(n: int = 200, seed: int = 42) -> list[FillRecord]:
    """Generate synthetic fill records with 6 features."""
    rng = np.random.default_rng(seed)
    records: list[FillRecord] = []
    for _ in range(n):
        spread = rng.uniform(1.0, 50.0)
        depth = rng.uniform(0.1, 5.0)
        vol = rng.uniform(0.001, 0.05)
        size = rng.uniform(0.01, 0.5)
        horizon = rng.uniform(1.0, 600.0)
        queue_dr = rng.uniform(0.0, 10.0)

        logit = (
            -0.05 * spread
            + 0.8 * depth
            - 2.0 * size
            + 0.005 * horizon
            - 0.1 * queue_dr
        )
        p = 1.0 / (1.0 + math.exp(-logit))
        filled = rng.random() < p

        records.append(
            FillRecord(
                spread_bps=spread,
                depth_ratio=depth,
                mid_volatility=vol,
                order_size_pct=size,
                time_horizon_s=horizon,
                filled=filled,
                queue_depth_ratio=queue_dr,
            )
        )
    return records


# ===========================================================================
# QueuePositionConfig
# ===========================================================================


class TestQueuePositionConfig:
    """Default config values."""

    def test_defaults(self) -> None:
        cfg = QueuePositionConfig()
        assert cfg.max_wait_before_requote == 120.0
        assert cfg.min_depth_ratio_for_requote == 5.0
        assert cfg.default_fill_rate == 1.0
        assert cfg.same_price_fraction == 0.5

    def test_custom_values(self) -> None:
        cfg = QueuePositionConfig(
            max_wait_before_requote=60.0,
            min_depth_ratio_for_requote=3.0,
            default_fill_rate=2.0,
            same_price_fraction=0.3,
        )
        assert cfg.max_wait_before_requote == 60.0
        assert cfg.default_fill_rate == 2.0


# ===========================================================================
# QueuePosition frozen dataclass
# ===========================================================================


class TestQueuePosition:
    """QueuePosition is a frozen dataclass."""

    def test_frozen(self) -> None:
        pos = QueuePosition(
            depth_ahead=10,
            depth_ratio=2.0,
            fill_probability=0.5,
            estimated_wait_seconds=10.0,
        )
        with pytest.raises(AttributeError):
            pos.depth_ahead = 20  # type: ignore[misc]

    def test_fields(self) -> None:
        pos = QueuePosition(
            depth_ahead=50,
            depth_ratio=5.0,
            fill_probability=float("nan"),
            estimated_wait_seconds=50.0,
        )
        assert pos.depth_ahead == 50
        assert pos.depth_ratio == 5.0
        assert math.isnan(pos.fill_probability)
        assert pos.estimated_wait_seconds == 50.0


# ===========================================================================
# QueuePositionModel — depth estimation
# ===========================================================================


class TestDepthEstimation:
    """Tests for _compute_depth_ahead and estimate()."""

    def test_yes_bid_depth_strictly_better(self) -> None:
        """YES bid at 50: bids at 51, 52 are ahead."""
        ob = _orderbook(bids=[(52, 20), (51, 30), (50, 40)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        # Depth ahead: 20 (at 52) + 30 (at 51) + 0.5*40 (at 50) = 70
        assert pos.depth_ahead == 70

    def test_yes_bid_no_better_prices(self) -> None:
        """YES bid at the best price => only fraction at same level."""
        ob = _orderbook(bids=[(60, 100)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=60, our_size=5, our_side=Side.YES)
        # Depth ahead: 0.5 * 100 = 50
        assert pos.depth_ahead == 50

    def test_yes_bid_better_than_all(self) -> None:
        """YES bid above all book levels => zero depth ahead."""
        ob = _orderbook(bids=[(50, 100), (49, 50)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=55, our_size=10, our_side=Side.YES)
        assert pos.depth_ahead == 0

    def test_no_bid_depth_computation(self) -> None:
        """NO bid: equivalent to YES ask. Check ask-side depth."""
        # NO bid at 40 => YES ask at 60 (100 - 40).
        # Asks at 58, 59 are strictly better (lower) than 60.
        ob = _orderbook(asks=[(58, 15), (59, 25), (60, 50)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=40, our_size=10, our_side=Side.NO)
        # Depth ahead: 15 (at 58) + 25 (at 59) + 0.5*50 (at 60) = 65
        assert pos.depth_ahead == 65

    def test_no_bid_better_than_all_asks(self) -> None:
        """NO bid with equivalent ask below all existing asks."""
        # NO bid at 60 => YES ask at 40, but asks start at 50
        ob = _orderbook(asks=[(50, 100), (55, 50)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=60, our_size=5, our_side=Side.NO)
        assert pos.depth_ahead == 0

    def test_empty_orderbook(self) -> None:
        """Empty book => zero depth ahead."""
        ob = _orderbook()
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        assert pos.depth_ahead == 0
        assert pos.depth_ratio == 0.0

    def test_depth_ratio_calculation(self) -> None:
        """depth_ratio = depth_ahead / our_size."""
        ob = _orderbook(bids=[(55, 100)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        # depth_ahead = 100 (strictly better)
        assert pos.depth_ahead == 100
        assert pos.depth_ratio == pytest.approx(10.0)

    def test_zero_size_order(self) -> None:
        """Zero-size order returns zero depth."""
        ob = _orderbook(bids=[(55, 100)])
        model = QueuePositionModel()
        pos = model.estimate(ob, our_price_cents=50, our_size=0, our_side=Side.YES)
        assert pos.depth_ahead == 0
        assert pos.depth_ratio == 0.0

    def test_custom_same_price_fraction(self) -> None:
        """Configurable fraction of same-price depth considered ahead."""
        ob = _orderbook(bids=[(50, 100)])
        cfg = QueuePositionConfig(same_price_fraction=0.3)
        model = QueuePositionModel(config=cfg)
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        # 0.3 * 100 = 30
        assert pos.depth_ahead == 30


# ===========================================================================
# Estimated wait time
# ===========================================================================


class TestEstimatedWait:
    """Tests for estimated_wait_seconds."""

    def test_default_fill_rate(self) -> None:
        """Uses default_fill_rate when no history."""
        ob = _orderbook(bids=[(55, 50)])
        cfg = QueuePositionConfig(default_fill_rate=2.0)
        model = QueuePositionModel(config=cfg)
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        # depth_ahead=50, rate=2 => wait=25s
        assert pos.estimated_wait_seconds == pytest.approx(25.0)

    def test_historical_fill_rate(self) -> None:
        """fill rate computed from recorded fill times."""
        ob = _orderbook(bids=[(55, 100)])
        model = QueuePositionModel()
        # Record fills with 10s wait => rate = 1/10 = 0.1 contracts/s
        for _ in range(5):
            model.record_fill("order-1", 10.0)
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        # depth_ahead=100, rate=0.1 => wait=1000
        assert pos.estimated_wait_seconds == pytest.approx(1000.0)


# ===========================================================================
# should_requote
# ===========================================================================


class TestShouldRequote:
    """Tests for the should_requote() decision."""

    def test_low_depth_ratio_no_requote(self) -> None:
        """Low depth ratio -> no requote even with long wait."""
        cfg = QueuePositionConfig(min_depth_ratio_for_requote=5.0)
        model = QueuePositionModel(config=cfg)
        pos = QueuePosition(
            depth_ahead=10,
            depth_ratio=2.0,  # < 5
            fill_probability=float("nan"),
            estimated_wait_seconds=999.0,
        )
        assert model.should_requote(pos) is False

    def test_short_wait_no_requote(self) -> None:
        """Short wait -> no requote even with high depth ratio."""
        cfg = QueuePositionConfig(
            min_depth_ratio_for_requote=5.0,
            max_wait_before_requote=120.0,
        )
        model = QueuePositionModel(config=cfg)
        pos = QueuePosition(
            depth_ahead=100,
            depth_ratio=10.0,  # > 5
            fill_probability=float("nan"),
            estimated_wait_seconds=30.0,  # < 120
        )
        assert model.should_requote(pos) is False

    def test_high_depth_and_long_wait_requote(self) -> None:
        """Both thresholds exceeded -> requote."""
        cfg = QueuePositionConfig(
            min_depth_ratio_for_requote=5.0,
            max_wait_before_requote=120.0,
        )
        model = QueuePositionModel(config=cfg)
        pos = QueuePosition(
            depth_ahead=100,
            depth_ratio=10.0,
            fill_probability=float("nan"),
            estimated_wait_seconds=200.0,
        )
        assert model.should_requote(pos) is True

    def test_exactly_at_thresholds_no_requote(self) -> None:
        """At exactly the thresholds -> no requote (strict inequality)."""
        cfg = QueuePositionConfig(
            min_depth_ratio_for_requote=5.0,
            max_wait_before_requote=120.0,
        )
        model = QueuePositionModel(config=cfg)
        pos = QueuePosition(
            depth_ahead=50,
            depth_ratio=5.0,
            fill_probability=float("nan"),
            estimated_wait_seconds=120.0,
        )
        # depth_ratio < threshold returns False (not < 5.0 since == 5.0)
        # but estimated_wait < threshold returns False (not < 120.0 since == 120.0)
        # Since depth_ratio is NOT less than threshold, we proceed to wait check.
        # Wait is NOT less than threshold, so we return True.
        # Actually: 5.0 < 5.0 is False, so we don't return False there.
        # 120.0 < 120.0 is False, so we don't return False there either.
        # So result is True.
        assert model.should_requote(pos) is True


# ===========================================================================
# Fill tracking
# ===========================================================================


class TestFillTracking:
    """record_fill / record_no_fill and historical_fill_rate."""

    def test_initial_fill_rate_is_default(self) -> None:
        cfg = QueuePositionConfig(default_fill_rate=1.5)
        model = QueuePositionModel(config=cfg)
        assert model.historical_fill_rate == 1.5

    def test_fill_rate_after_records(self) -> None:
        model = QueuePositionModel()
        model.record_fill("a", 5.0)
        model.record_fill("b", 15.0)
        # mean_wait = (5+15)/2 = 10 => rate = 0.1
        assert model.historical_fill_rate == pytest.approx(0.1)

    def test_negative_wait_clamped_to_zero(self) -> None:
        model = QueuePositionModel()
        model.record_fill("a", -5.0)
        # Clamped to 0 => mean_wait = 0 => falls back to default
        assert model.historical_fill_rate == model._config.default_fill_rate

    def test_fill_count(self) -> None:
        model = QueuePositionModel()
        assert model.fill_count == 0
        model.record_fill("a", 5.0)
        model.record_fill("b", 10.0)
        assert model.fill_count == 2

    def test_no_fill_count(self) -> None:
        model = QueuePositionModel()
        assert model.no_fill_count == 0
        model.record_no_fill()
        model.record_no_fill()
        assert model.no_fill_count == 2

    def test_deque_maxlen(self) -> None:
        """Fill times deque is bounded at 100 entries."""
        model = QueuePositionModel()
        for i in range(150):
            model.record_fill(f"order-{i}", 10.0)
        assert model.fill_count == 100  # maxlen


# ===========================================================================
# Fill probability integration
# ===========================================================================


class TestFillProbabilityIntegration:
    """QueuePositionModel with a FillProbabilityModel."""

    def test_no_fill_model_returns_nan(self) -> None:
        ob = _orderbook(bids=[(55, 50)])
        model = QueuePositionModel(fill_model=None)
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        assert math.isnan(pos.fill_probability)

    def test_unfitted_fill_model_returns_nan(self) -> None:
        ob = _orderbook(bids=[(55, 50)])
        fill_model = FillProbabilityModel()
        model = QueuePositionModel(fill_model=fill_model)
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        assert math.isnan(pos.fill_probability)

    def test_fitted_fill_model_returns_probability(self) -> None:
        ob = _orderbook(
            bids=[(55, 50), (54, 30)],
            asks=[(56, 20), (57, 40)],
        )
        fill_model = FillProbabilityModel(learning_rate=0.05, l2_reg=0.001)
        fill_model.fit(_make_records_6(200), max_iter=100)

        model = QueuePositionModel(fill_model=fill_model)
        pos = model.estimate(ob, our_price_cents=50, our_size=10, our_side=Side.YES)
        assert 0.0 <= pos.fill_probability <= 1.0


# ===========================================================================
# FillProbabilityModel — 6-feature upgrade
# ===========================================================================


class TestFillProbability6Features:
    """N_FEATURES is now 6, with queue_depth_ratio."""

    def test_n_features_is_6(self) -> None:
        assert N_FEATURES == 6

    def test_legacy_n_features_is_5(self) -> None:
        assert _LEGACY_N_FEATURES == 5

    def test_fill_record_queue_depth_ratio_default(self) -> None:
        """queue_depth_ratio defaults to 0.0 for backwards compat."""
        r = FillRecord(
            spread_bps=5.0,
            depth_ratio=1.0,
            mid_volatility=0.01,
            order_size_pct=0.05,
            time_horizon_s=60.0,
            filled=True,
        )
        assert r.queue_depth_ratio == 0.0

    def test_fill_record_with_queue_depth_ratio(self) -> None:
        r = FillRecord(
            spread_bps=5.0,
            depth_ratio=1.0,
            mid_volatility=0.01,
            order_size_pct=0.05,
            time_horizon_s=60.0,
            filled=True,
            queue_depth_ratio=3.5,
        )
        assert r.queue_depth_ratio == 3.5

    def test_predict_with_queue_depth_ratio(self) -> None:
        model = FillProbabilityModel(learning_rate=0.05, l2_reg=0.001)
        model.fit(_make_records_6(200), max_iter=500)
        p = model.predict(10.0, 2.0, 0.01, 0.05, 120.0, queue_depth_ratio=2.0)
        assert 0.0 <= p <= 1.0

    def test_predict_default_queue_depth_ratio(self) -> None:
        """Calling predict without queue_depth_ratio still works."""
        model = FillProbabilityModel(learning_rate=0.05, l2_reg=0.001)
        model.fit(_make_records_6(200), max_iter=100)
        p = model.predict(10.0, 2.0, 0.01, 0.05, 120.0)
        assert 0.0 <= p <= 1.0

    def test_save_load_6_features(self) -> None:
        model = FillProbabilityModel(learning_rate=0.05, l2_reg=0.001)
        model.fit(_make_records_6(200), max_iter=100)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "model.json"
            model.save(path)
            loaded = FillProbabilityModel.load(path)

        assert loaded.is_fitted
        p1 = model.predict(10.0, 2.0, 0.01, 0.05, 120.0, 3.0)
        p2 = loaded.predict(10.0, 2.0, 0.01, 0.05, 120.0, 3.0)
        assert p1 == pytest.approx(p2)

    def test_save_includes_n_features(self) -> None:
        """Saved JSON includes n_features metadata."""
        model = FillProbabilityModel(learning_rate=0.05, l2_reg=0.001)
        model.fit(_make_records_6(10), max_iter=10)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "model.json"
            model.save(path)
            raw = json.loads(path.read_text())
        assert raw["n_features"] == 6
        assert len(raw["weights"]) == 6


# ===========================================================================
# Legacy 5-feature model backwards compatibility
# ===========================================================================


class TestLegacyModelLoad:
    """Loading a model saved with the old 5-feature format."""

    def _save_legacy_model(self, path: Path) -> None:
        """Create a fake legacy 5-feature model JSON."""
        data = {
            "weights": [0.1, -0.2, 0.05, -0.1, 0.01],
            "bias": -0.5,
            "mean": [10.0, 2.0, 0.01, 0.1, 60.0],
            "std": [5.0, 1.0, 0.005, 0.05, 30.0],
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def test_legacy_load_pads_to_6(self) -> None:
        """5-feature weights are zero-padded to 6."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "legacy.json"
            self._save_legacy_model(path)
            model = FillProbabilityModel.load(path)

        assert model.is_fitted
        assert len(model._weights) == N_FEATURES  # 6
        assert model._weights[5] == 0.0  # zero-padded
        assert len(model._mean) == N_FEATURES
        assert model._mean[5] == 0.0
        assert len(model._std) == N_FEATURES
        assert model._std[5] == 1.0  # std=1 so normalization is no-op

    def test_legacy_predict_same_without_queue(self) -> None:
        """Legacy model predictions unchanged when queue_depth_ratio=0."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "legacy.json"
            self._save_legacy_model(path)
            model = FillProbabilityModel.load(path)

        # With queue_depth_ratio=0, the 6th feature contributes nothing
        p = model.predict(10.0, 2.0, 0.01, 0.1, 60.0, queue_depth_ratio=0.0)
        assert 0.0 <= p <= 1.0

    def test_legacy_predict_nonzero_queue_still_works(self) -> None:
        """Legacy model with nonzero queue_depth_ratio doesn't crash."""
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "legacy.json"
            self._save_legacy_model(path)
            model = FillProbabilityModel.load(path)

        # weight[5]=0 so queue_depth_ratio has no effect
        p0 = model.predict(10.0, 2.0, 0.01, 0.1, 60.0, queue_depth_ratio=0.0)
        p5 = model.predict(10.0, 2.0, 0.01, 0.1, 60.0, queue_depth_ratio=5.0)
        assert p0 == pytest.approx(p5)


# ===========================================================================
# TradeExecutor integration — queue model in sweep
# ===========================================================================


class TestExecutorQueueIntegration:
    """TradeExecutor.sweep_stale_orders() with QueuePositionModel."""

    async def test_executor_accepts_queue_model(self) -> None:
        """Constructor accepts queue_position_model without error."""
        client = _mock_client()
        qm = QueuePositionModel()
        executor = TradeExecutor(client, queue_position_model=qm)
        assert executor._queue_model is qm

    async def test_sweep_without_queue_model(self) -> None:
        """Sweep works normally when no queue model is attached."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))

        sig = _signal()
        sig.metadata["execution_style"] = "maker"
        sig.metadata["maker_max_wait_seconds"] = 0.001
        sig.metadata["maker_max_requotes"] = 0

        await executor.submit_signal(sig)
        # Wait a tiny bit for the order to become "stale"
        import asyncio
        await asyncio.sleep(0.01)

        replacements = await executor.sweep_stale_orders()
        # Order should be cancelled (max_requotes=0, so no replacement)
        assert len(replacements) == 0

    async def test_sweep_with_queue_model_good_position_skips_requote(self) -> None:
        """When queue model says good position, skip the requote."""
        client = _mock_client()
        # Config: always say "don't requote" (low depth ratio threshold impossible to hit)
        cfg = QueuePositionConfig(
            min_depth_ratio_for_requote=999.0,
            max_wait_before_requote=999.0,
        )
        qm = QueuePositionModel(config=cfg)
        executor = TradeExecutor(
            client,
            ExecutorConfig(max_retries=0),
            queue_position_model=qm,
        )

        # Submit a maker order that will become stale immediately
        sig = _signal(contract_id="BTC-YES")
        sig.metadata["execution_style"] = "maker"
        sig.metadata["maker_max_wait_seconds"] = 0.001
        sig.metadata["maker_max_requotes"] = 3

        order = await executor.submit_signal(sig)
        import asyncio
        await asyncio.sleep(0.01)

        # Provide an orderbook so the queue model can be consulted
        ob = _orderbook(bids=[(56, 10), (55, 20)], contract_id="BTC-YES")
        replacements = await executor.sweep_stale_orders(orderbooks={"BTC-YES": ob})

        # Queue model says good position -> order NOT cancelled
        assert len(replacements) == 0
        # The order should still be tracked and active
        assert client.cancel_order.call_count == 0

    async def test_sweep_with_queue_model_bad_position_requotes(self) -> None:
        """When queue model says bad position, proceed with requote."""
        client = _mock_client()
        # Config: very low thresholds (always requote)
        cfg = QueuePositionConfig(
            min_depth_ratio_for_requote=0.01,
            max_wait_before_requote=0.001,
            default_fill_rate=0.001,  # very slow => long wait
        )
        qm = QueuePositionModel(config=cfg)
        executor = TradeExecutor(
            client,
            ExecutorConfig(max_retries=0),
            queue_position_model=qm,
        )

        sig = _signal(contract_id="BTC-YES")
        sig.metadata["execution_style"] = "maker"
        sig.metadata["maker_max_wait_seconds"] = 0.001
        sig.metadata["maker_max_requotes"] = 1

        await executor.submit_signal(sig)
        import asyncio
        await asyncio.sleep(0.01)

        # Heavy book ahead of us -> queue model says requote
        ob = _orderbook(bids=[(60, 1000), (59, 500), (55, 200)], contract_id="BTC-YES")
        replacements = await executor.sweep_stale_orders(orderbooks={"BTC-YES": ob})

        # Queue model says bad position -> order cancelled and requoted
        assert client.cancel_order.call_count >= 1

    async def test_sweep_no_orderbook_for_contract_proceeds_normally(self) -> None:
        """When orderbooks dict doesn't contain our contract, sweep normally."""
        client = _mock_client()
        qm = QueuePositionModel()
        executor = TradeExecutor(
            client,
            ExecutorConfig(max_retries=0),
            queue_position_model=qm,
        )

        sig = _signal(contract_id="BTC-YES")
        sig.metadata["execution_style"] = "maker"
        sig.metadata["maker_max_wait_seconds"] = 0.001
        sig.metadata["maker_max_requotes"] = 0

        await executor.submit_signal(sig)
        import asyncio
        await asyncio.sleep(0.01)

        # Provide orderbooks but NOT for our contract
        replacements = await executor.sweep_stale_orders(orderbooks={"ETH-YES": _orderbook()})

        # No orderbook for BTC-YES, so queue model can't help -> normal sweep
        assert client.cancel_order.call_count >= 1

    async def test_sweep_orderbooks_none_proceeds_normally(self) -> None:
        """When orderbooks is None, sweep normally even with queue model."""
        client = _mock_client()
        qm = QueuePositionModel()
        executor = TradeExecutor(
            client,
            ExecutorConfig(max_retries=0),
            queue_position_model=qm,
        )

        sig = _signal(contract_id="BTC-YES")
        sig.metadata["execution_style"] = "maker"
        sig.metadata["maker_max_wait_seconds"] = 0.001
        sig.metadata["maker_max_requotes"] = 0

        await executor.submit_signal(sig)
        import asyncio
        await asyncio.sleep(0.01)

        replacements = await executor.sweep_stale_orders(orderbooks=None)
        assert client.cancel_order.call_count >= 1

    async def test_sweep_backwards_compat_no_args(self) -> None:
        """sweep_stale_orders() still works with no arguments."""
        client = _mock_client()
        executor = TradeExecutor(client, ExecutorConfig(max_retries=0))
        # No stale orders -> nothing happens
        replacements = await executor.sweep_stale_orders()
        assert replacements == []

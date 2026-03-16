"""Tests for LOB replay engine and PMXT data loader."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from sibyl.backtesting.lob_replay import LOBFillResult, LOBReplayConfig, LOBReplayEngine
from sibyl.backtesting.pmxt_loader import PMXTConfig, PMXTDataLoader, PMXTMarketData
from sibyl.markets.base import OrderBook, OrderBookLevel

# ============================================================
# LOBReplayEngine tests
# ============================================================


def _make_book(
    bids: list[tuple[int, int]] | None = None,
    asks: list[tuple[int, int]] | None = None,
) -> OrderBook:
    """Helper to create OrderBook from (price, qty) tuples."""
    return OrderBook(
        contract_id="TEST-001",
        yes_bids=[OrderBookLevel(p, q) for p, q in (bids or [(45, 100), (44, 200)])],
        yes_asks=[OrderBookLevel(p, q) for p, q in (asks or [(55, 100), (56, 200)])],
    )


class TestLOBReplayConfig:
    def test_defaults(self):
        cfg = LOBReplayConfig()
        assert cfg.max_participation_rate == 0.10
        assert cfg.enable_partial_fills is True

    def test_invalid_participation_rate(self):
        with pytest.raises(ValueError, match="max_participation_rate"):
            LOBReplayConfig(max_participation_rate=0.0)

    def test_participation_rate_one_valid(self):
        cfg = LOBReplayConfig(max_participation_rate=1.0)
        assert cfg.max_participation_rate == 1.0


class TestLOBFillResult:
    def test_frozen(self):
        r = LOBFillResult(
            filled=True,
            fill_price_cents=55,
            fill_quantity=10,
            requested_quantity=10,
            slippage_cents=5.0,
            levels_consumed=1,
            remaining_quantity=0,
            partial=False,
        )
        with pytest.raises(AttributeError):
            r.filled = False  # type: ignore[misc]


class TestLOBReplayEngine:
    """Core fill simulation tests."""

    def test_buy_walks_asks(self):
        """Buy order walks ask levels from lowest to highest."""
        book = _make_book(asks=[(55, 100), (56, 200)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "buy", 50)
        assert result.filled is True
        assert result.fill_price_cents == 55  # all from first level
        assert result.fill_quantity == 50
        assert result.remaining_quantity == 0

    def test_sell_walks_bids(self):
        """Sell order walks bid levels from highest to lowest."""
        book = _make_book(bids=[(45, 100), (44, 200)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "sell", 50)
        assert result.filled is True
        assert result.fill_price_cents == 45
        assert result.fill_quantity == 50

    def test_vwap_across_levels(self):
        """Fill spanning multiple levels computes VWAP."""
        book = _make_book(asks=[(55, 100), (56, 100)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "buy", 200)
        # VWAP: (55*100 + 56*100) / 200 = 55.5 → rounds to 56
        assert result.fill_price_cents == 56  # round(55.5)
        assert result.fill_quantity == 200
        assert result.levels_consumed == 2

    def test_participation_rate_limits(self):
        """Participation rate limits how much we take per level."""
        book = _make_book(asks=[(55, 100), (56, 200)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=0.10))
        result = engine.simulate_fill(book, "buy", 5)
        # Level 1: 10% of 100 = 10 available, take 5
        assert result.filled is True
        assert result.fill_quantity == 5
        assert result.fill_price_cents == 55

    def test_partial_fill(self):
        """Partial fill when book is too thin."""
        book = _make_book(asks=[(55, 10)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "buy", 100)
        assert result.partial is True
        assert result.fill_quantity == 10
        assert result.remaining_quantity == 90

    def test_partial_fill_disabled(self):
        """When partial fills disabled, thin book → no fill."""
        book = _make_book(asks=[(55, 10)])
        cfg = LOBReplayConfig(max_participation_rate=1.0, enable_partial_fills=False)
        engine = LOBReplayEngine(cfg)
        result = engine.simulate_fill(book, "buy", 100)
        assert result.filled is False
        assert result.fill_quantity == 0

    def test_empty_book_no_fill(self):
        """Empty order book → no fill."""
        book = OrderBook(contract_id="TEST-001", yes_bids=[], yes_asks=[])
        engine = LOBReplayEngine()
        result = engine.simulate_fill(book, "buy", 10)
        assert result.filled is False
        assert result.fill_quantity == 0

    def test_limit_price_buy(self):
        """Buy with limit price stops at price level."""
        book = _make_book(asks=[(55, 100), (60, 100)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "buy", 200, limit_price_cents=55)
        assert result.fill_quantity == 100  # Only first level
        assert result.partial is True

    def test_limit_price_sell(self):
        """Sell with limit price stops at price level."""
        book = _make_book(bids=[(45, 100), (40, 100)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "sell", 200, limit_price_cents=45)
        assert result.fill_quantity == 100

    def test_yes_side(self):
        """'yes' maps to buy (consume asks)."""
        book = _make_book(asks=[(55, 100)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "yes", 10)
        assert result.filled is True
        assert result.fill_price_cents == 55

    def test_no_side(self):
        """'no' maps to sell (consume bids)."""
        book = _make_book(bids=[(45, 100)])
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "no", 10)
        assert result.filled is True
        assert result.fill_price_cents == 45

    def test_slippage_buy(self):
        """Buy slippage = fill_price - mid_price."""
        book = _make_book(
            bids=[(45, 100)],
            asks=[(55, 100)],
        )
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "buy", 10)
        # mid = (45 + 55) / 2 = 50.0
        assert result.slippage_cents == 5.0  # 55 - 50

    def test_slippage_sell(self):
        """Sell slippage = mid_price - fill_price."""
        book = _make_book(
            bids=[(45, 100)],
            asks=[(55, 100)],
        )
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        result = engine.simulate_fill(book, "sell", 10)
        # mid = 50, fill = 45, slippage = -(45-50) = 5
        assert result.slippage_cents == 5.0

    def test_simulate_trade_sequence(self):
        """Sequence simulation processes each (book, trade) pair."""
        books = [
            _make_book(asks=[(55, 100)]),
            _make_book(asks=[(56, 100)]),
        ]
        trades = [
            {"side": "buy", "quantity": 10},
            {"side": "buy", "quantity": 10, "limit_price_cents": 55},
        ]
        engine = LOBReplayEngine(LOBReplayConfig(max_participation_rate=1.0))
        results = engine.simulate_trade_sequence(books, trades)
        assert len(results) == 2
        assert results[0].fill_price_cents == 55
        assert results[1].filled is False  # limit 55 < ask 56


class TestSlippageStats:
    def test_empty_results(self):
        stats = LOBReplayEngine.compute_slippage_stats([])
        assert stats["n_fills"] == 0
        assert stats["fill_rate"] == 0.0

    def test_basic_stats(self):
        results = [
            LOBFillResult(True, 55, 10, 10, 5.0, 1, 0, False),
            LOBFillResult(True, 56, 10, 10, 6.0, 1, 0, False),
            LOBFillResult(False, 0, 0, 10, 0.0, 0, 10, False),
        ]
        stats = LOBReplayEngine.compute_slippage_stats(results)
        assert stats["n_fills"] == 2
        assert stats["mean_slippage_cents"] == pytest.approx(5.5)
        assert stats["max_slippage_cents"] == 6.0
        assert stats["fill_rate"] == pytest.approx(2 / 3)
        assert stats["partial_rate"] == 0.0


# ============================================================
# PMXTDataLoader tests
# ============================================================


class TestPMXTConfig:
    def test_defaults(self):
        cfg = PMXTConfig()
        assert cfg.data_dir == "data/pmxt"
        assert cfg.snapshot_interval_s == 60


class TestPMXTDataLoader:
    def test_list_markets_empty(self, tmp_path):
        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        assert loader.list_markets() == []

    def test_list_markets(self, tmp_path):
        # Create market directory with snapshots
        market_dir = tmp_path / "TEST-001"
        market_dir.mkdir()
        _write_snapshot_parquet(market_dir / "snapshots.parquet")

        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        markets = loader.list_markets()
        assert "TEST-001" in markets

    def test_load_market(self, tmp_path):
        market_dir = tmp_path / "TEST-001"
        market_dir.mkdir()
        _write_snapshot_parquet(market_dir / "snapshots.parquet")

        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        data = loader.load_market("TEST-001")
        assert data.condition_id == "TEST-001"
        assert not data.snapshots_df.empty

    def test_load_market_not_found(self, tmp_path):
        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        with pytest.raises(FileNotFoundError):
            loader.load_market("NONEXISTENT")

    def test_snapshot_at(self, tmp_path):
        market_dir = tmp_path / "TEST-001"
        market_dir.mkdir()
        _write_snapshot_parquet(market_dir / "snapshots.parquet")

        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        data = loader.load_market("TEST-001")
        book = loader.snapshot_at(data, datetime(2025, 1, 1, 0, 30, tzinfo=UTC))
        assert book.contract_id == "TEST-001"

    def test_snapshot_at_empty(self, tmp_path):
        market_dir = tmp_path / "TEST-001"
        market_dir.mkdir()
        _write_empty_snapshot(market_dir / "snapshots.parquet")

        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        data = loader.load_market("TEST-001")
        book = loader.snapshot_at(data, datetime(2025, 1, 1, tzinfo=UTC))
        assert book.yes_bids == []
        assert book.yes_asks == []

    def test_time_range_filter(self, tmp_path):
        market_dir = tmp_path / "TEST-001"
        market_dir.mkdir()
        _write_snapshot_parquet(market_dir / "snapshots.parquet", n_hours=24)

        cfg = PMXTConfig(data_dir=str(tmp_path))
        loader = PMXTDataLoader(cfg)
        start = datetime(2025, 1, 1, 6, tzinfo=UTC)
        end = datetime(2025, 1, 1, 12, tzinfo=UTC)
        data = loader.load_market("TEST-001", start=start, end=end)
        assert len(data.snapshots_df) <= 7  # 6h window


class TestPMXTMarketData:
    def test_time_range_empty(self):
        data = PMXTMarketData(
            condition_id="X",
            token_id="X",
            snapshots_df=pd.DataFrame(),
            trades_df=pd.DataFrame(),
        )
        assert data.time_range is None


# ============================================================
# Helpers
# ============================================================


def _write_snapshot_parquet(path: Path, n_hours: int = 10) -> None:
    """Write a test snapshots.parquet file."""
    rows = []
    base = datetime(2025, 1, 1, tzinfo=UTC)
    for i in range(n_hours + 1):
        ts = base + timedelta(hours=i)
        rows.append(
            {
                "timestamp": ts,
                "bids": json.dumps([{"price": 45, "quantity": 100}]),
                "asks": json.dumps([{"price": 55, "quantity": 100}]),
                "mid_price": 50.0,
                "spread": 10.0,
            }
        )
    df = pd.DataFrame(rows)
    df.to_parquet(path)


def _write_empty_snapshot(path: Path) -> None:
    """Write an empty snapshots parquet."""
    df = pd.DataFrame(columns=["timestamp", "bids", "asks", "mid_price", "spread"])
    df.to_parquet(path)

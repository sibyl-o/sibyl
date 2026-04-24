"""Unit tests for the Kraken v2 LOB adapter."""

from __future__ import annotations

import json

from sibyl.ingestion.exchange_adapters.kraken_lob import (
    KrakenLOBAdapter,
    _kraken_depth_for,
)
from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    NormalizedBookEvent,
    NormalizedTradeEvent,
)


def _mk_adapter(tmp_path) -> KrakenLOBAdapter:
    cfg = CaptureConfig(
        exchange="kraken",
        symbols=["BTC/USD"],
        output_dir=tmp_path,
        depth_levels=5,
    )
    return KrakenLOBAdapter(cfg)


def test_kraken_depth_for_snaps_to_supported_tier() -> None:
    assert _kraken_depth_for(1) == 10
    assert _kraken_depth_for(10) == 10
    assert _kraken_depth_for(25) == 25
    assert _kraken_depth_for(600) == 1000


def test_kraken_parse_book_snapshot(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    frame = json.dumps(
        {
            "channel": "book",
            "type": "snapshot",
            "data": [
                {
                    "symbol": "BTC/USD",
                    "bids": [{"price": 50000.0, "qty": 1.0}],
                    "asks": [{"price": 50001.0, "qty": 0.5}],
                    "timestamp": "2025-01-10T04:23:34.123456Z",
                }
            ],
        }
    )
    events = adapter.parse_frame(frame)
    assert len(events) == 2
    assert all(isinstance(e, NormalizedBookEvent) for e in events)
    book_events = [e for e in events if isinstance(e, NormalizedBookEvent)]
    sides = sorted(e.side for e in book_events)
    assert sides == ["ask", "bid"]
    for e in book_events:
        assert e.update_type == "snapshot"
        assert e.symbol == "BTC/USD"
        assert e.ts_ns > 0


def test_kraken_parse_trade(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    frame = json.dumps(
        {
            "channel": "trade",
            "type": "update",
            "data": [
                {
                    "symbol": "BTC/USD",
                    "side": "buy",
                    "price": 50000.5,
                    "qty": 0.25,
                    "timestamp": "2025-01-10T04:23:34.500000Z",
                    "trade_id": 98765,
                }
            ],
        }
    )
    events = adapter.parse_frame(frame)
    assert len(events) == 1
    trade = events[0]
    assert isinstance(trade, NormalizedTradeEvent)
    assert trade.side == "buy"
    assert trade.price == 50000.5
    assert trade.trade_id == "98765"


def test_kraken_ignores_non_book_channels(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    assert adapter.parse_frame(json.dumps({"channel": "heartbeat"})) == []
    assert adapter.parse_frame(json.dumps({"method": "subscribe", "result": {}})) == []
    assert adapter.parse_frame("{broken") == []

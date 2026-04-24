"""Unit tests for the Bybit LOB adapter."""

from __future__ import annotations

import json

from sibyl.ingestion.exchange_adapters.bybit_lob import (
    BybitLOBAdapter,
    _bybit_depth_for,
)
from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    NormalizedBookEvent,
    NormalizedTradeEvent,
)


def _mk_adapter(tmp_path) -> BybitLOBAdapter:
    cfg = CaptureConfig(
        exchange="bybit",
        symbols=["BTCUSDT"],
        output_dir=tmp_path,
        depth_levels=5,
    )
    return BybitLOBAdapter(cfg)


def test_bybit_depth_snaps_to_supported_tier() -> None:
    assert _bybit_depth_for(1) == 1
    assert _bybit_depth_for(5) == 50
    assert _bybit_depth_for(50) == 50
    assert _bybit_depth_for(200) == 200
    assert _bybit_depth_for(201) == 500


def test_bybit_parse_orderbook_snapshot(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    frame = json.dumps(
        {
            "topic": "orderbook.50.BTCUSDT",
            "type": "snapshot",
            "ts": 1_700_000_000_123,
            "data": {
                "s": "BTCUSDT",
                "b": [["50000", "1.5"], ["49999", "0.5"]],
                "a": [["50001", "0.25"]],
            },
        }
    )
    events = adapter.parse_frame(frame)
    assert len(events) == 3
    assert all(isinstance(e, NormalizedBookEvent) for e in events)
    book_events = [e for e in events if isinstance(e, NormalizedBookEvent)]
    assert book_events[0].side == "bid"
    assert book_events[0].price == 50000.0
    assert book_events[0].size == 1.5
    assert book_events[0].update_type == "snapshot"
    assert book_events[0].ts_ns == 1_700_000_000_123 * 1_000_000
    assert book_events[-1].side == "ask"


def test_bybit_parse_public_trade(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    frame = json.dumps(
        {
            "topic": "publicTrade.BTCUSDT",
            "type": "snapshot",
            "data": [
                {
                    "T": 1_700_000_000_456,
                    "s": "BTCUSDT",
                    "S": "Buy",
                    "v": "0.1",
                    "p": "50000.5",
                    "i": "abc-1",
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
    assert trade.trade_id == "abc-1"


def test_bybit_ignores_unknown_topic(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    assert adapter.parse_frame(json.dumps({"topic": "tickers.BTCUSDT", "data": {}})) == []
    assert adapter.parse_frame("not json") == []
    assert adapter.parse_frame(json.dumps({"no_topic": 1})) == []

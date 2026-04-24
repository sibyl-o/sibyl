"""Unit tests for the Alpaca LOB adapter."""

from __future__ import annotations

import json

from sibyl.ingestion.exchange_adapters.alpaca_lob import (
    AlpacaLOBAdapter,
    _choose_url,
    _looks_like_crypto,
)
from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    NormalizedBookEvent,
    NormalizedTradeEvent,
)


def _mk_adapter(tmp_path) -> AlpacaLOBAdapter:
    cfg = CaptureConfig(
        exchange="alpaca",
        symbols=["BTC/USD"],
        output_dir=tmp_path,
        depth_levels=1,
    )
    return AlpacaLOBAdapter(cfg)


def test_alpaca_url_selection() -> None:
    assert _looks_like_crypto("BTC/USD")
    assert not _looks_like_crypto("AAPL")
    # Crypto symbol → crypto stream; equity → IEX stream.
    assert "crypto" in _choose_url(["BTC/USD"])
    assert "iex" in _choose_url(["AAPL"])


def test_alpaca_parse_quote(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    frame = json.dumps(
        [
            {
                "T": "q",
                "S": "BTC/USD",
                "bp": 50000.0,
                "bs": 1.2,
                "ap": 50001.0,
                "as": 0.8,
                "t": "2025-01-10T04:23:34.123456Z",
            }
        ]
    )
    events = adapter.parse_frame(frame)
    # One bid + one ask emitted per quote.
    assert len(events) == 2
    assert all(isinstance(e, NormalizedBookEvent) for e in events)
    book_events = [e for e in events if isinstance(e, NormalizedBookEvent)]
    assert {e.side for e in book_events} == {"bid", "ask"}
    bid = next(e for e in book_events if e.side == "bid")
    ask = next(e for e in book_events if e.side == "ask")
    assert bid.price == 50000.0 and bid.size == 1.2
    assert ask.price == 50001.0 and ask.size == 0.8
    assert bid.update_type == "delta"  # Alpaca feed has no snapshot concept


def test_alpaca_parse_trade(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    frame = json.dumps(
        [
            {
                "T": "t",
                "S": "BTC/USD",
                "p": 50000.5,
                "s": 0.1,
                "t": "2025-01-10T04:23:34.123456Z",
                "i": "alpaca-abc",
            }
        ]
    )
    events = adapter.parse_frame(frame)
    assert len(events) == 1
    trade = events[0]
    assert isinstance(trade, NormalizedTradeEvent)
    assert trade.trade_id == "alpaca-abc"
    assert trade.price == 50000.5
    assert trade.size == 0.1


def test_alpaca_ignores_subscription_ack(tmp_path) -> None:
    adapter = _mk_adapter(tmp_path)
    # Subscription acks arrive as {"T": "subscription", ...} - ignored.
    assert adapter.parse_frame(json.dumps([{"T": "subscription", "trades": []}])) == []
    assert adapter.parse_frame(json.dumps([{"T": "success", "msg": "auth"}])) == []
    assert adapter.parse_frame("not json") == []

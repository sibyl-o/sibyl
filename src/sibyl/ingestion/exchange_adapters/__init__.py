"""Exchange-specific adapters for :mod:`sibyl.ingestion.lob_capture`.

Each adapter is an async iterator that connects to a public WS feed,
subscribes to order-book + trade channels for the configured symbols,
and yields :class:`sibyl.ingestion.lob_capture.NormalizedBookEvent` /
``NormalizedTradeEvent`` records.

``build_adapter`` is a factory the capturer/CLI uses to construct the
right adapter for the configured exchange.
"""

from __future__ import annotations

from sibyl.ingestion.exchange_adapters.alpaca_lob import AlpacaLOBAdapter
from sibyl.ingestion.exchange_adapters.bybit_lob import BybitLOBAdapter
from sibyl.ingestion.exchange_adapters.bybit_rest_lob import BybitRestLOBAdapter
from sibyl.ingestion.exchange_adapters.kraken_lob import KrakenLOBAdapter
from sibyl.ingestion.exchange_adapters.kraken_rest_lob import KrakenRestLOBAdapter
from sibyl.ingestion.lob_capture import CaptureConfig, ExchangeAdapter

__all__ = [
    "AlpacaLOBAdapter",
    "BybitLOBAdapter",
    "BybitRestLOBAdapter",
    "KrakenLOBAdapter",
    "KrakenRestLOBAdapter",
    "build_adapter",
]


def build_adapter(config: CaptureConfig) -> ExchangeAdapter:
    """Factory: map ``config.exchange`` → adapter instance."""
    key = config.exchange.lower()
    if key == "bybit":
        return BybitLOBAdapter(config)
    if key in ("bybit-rest", "bybit_rest"):
        return BybitRestLOBAdapter(config)
    if key == "kraken":
        return KrakenLOBAdapter(config)
    if key in ("kraken-rest", "kraken_rest"):
        return KrakenRestLOBAdapter(config)
    if key == "alpaca":
        return AlpacaLOBAdapter(config)
    raise ValueError(
        f"Unsupported exchange {config.exchange!r}. "
        "Supported: bybit, bybit-rest, kraken, kraken-rest, alpaca."
    )

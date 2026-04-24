"""Sibyl market-data ingestion.

This subpackage captures raw order-book and trade events from supported
exchanges and persists them to per-day parquet files. The files are the
input corpus for :mod:`sibyl.execution.lob_replay` (LOBReplayEngine) and
:mod:`sibyl.execution.queue_position_model` (QueuePositionModel).

The capture layer is intentionally thin:

1. ``CaptureConfig`` — dataclass describing what to capture.
2. ``LOBCapturer`` — async orchestrator (connect → subscribe → buffer →
   flush to parquet on a timer).
3. ``exchange_adapters`` — per-exchange async iterators that normalize
   raw WS frames into a common event dict.

Parquet schema is stable across exchanges (see docstring on
``_book_schema`` / ``_trade_schema``) so replay and queue-position
models don't need per-exchange branches.
"""

from __future__ import annotations

from sibyl.ingestion.lob_capture import (
    CaptureConfig,
    LOBCapturer,
    NormalizedBookEvent,
    NormalizedTradeEvent,
)

__all__ = [
    "CaptureConfig",
    "LOBCapturer",
    "NormalizedBookEvent",
    "NormalizedTradeEvent",
]

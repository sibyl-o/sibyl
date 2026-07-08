"""Append-only options trade log (data/options_trades.jsonl) — shared writer.

One JSONL entry per order RESPONSE (proxy) or terminal fill confirmation
(FillTracker). The per-strategy sleeve ledger (trading/sleeves) replays these
entries with cumulative per-request_id fill tracking, so a placement entry
("partial", filled_quantity=0) followed by a terminal entry ("filled",
filled_quantity=N) books exactly the N-contract increment.
Lines carry nullable bid_cents/ask_cents/quote_ts (Phase-5 W1-C forward NBBO
capture; null = unknown).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_TRADE_LOG_PATH = Path("data/options_trades.jsonl")


def append_trade_log_entry(
    path: Path,
    *,
    request_id: str,
    strategy: str,
    underlying: str,
    legs: list[dict],
    status: str,
    fill_price_cents: int,
    filled_quantity: int,
    order_id: str,
    error: str | None = None,
    bid_cents: int | None = None,
    ask_cents: int | None = None,
    quote_ts: str | None = None,
) -> None:
    """Append one entry; best-effort (a log failure must never break the order path)."""
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "request_id": request_id,
        "strategy": strategy,
        "underlying": underlying,
        "legs": legs,
        "status": status,
        "fill_price_cents": fill_price_cents,
        "filled_quantity": filled_quantity,
        "order_id": order_id,
        # Phase-5 W1-C: nullable NBBO reference at write time (forward capture —
        # no consumer yet; null = quote honestly unknown, never fabricated).
        "bid_cents": bid_cents,
        "ask_cents": ask_cents,
        "quote_ts": quote_ts,
        "error": error,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")
    except Exception:
        # WARNING, not debug: this is the measurement path's input — a
        # persistent write failure (disk full, permissions) silently starves
        # per-strategy attribution (panel review #1201).
        logger.warning(
            "Trade log write FAILED for request %s (order %s) — fill NOT recorded",
            request_id,
            order_id,
            exc_info=True,
        )

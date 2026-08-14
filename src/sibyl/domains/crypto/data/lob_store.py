"""Read-side of the CEX LOB capture corpus (S5b).

The write-side is ``scripts/run_lob_capture.py`` →
:class:`sibyl.ingestion.lob_capture.LOBCapturer`, which persists per-day
parquet files under ``data/lob/<venue>/`` (production venue: Kraken
spot — a CF Benchmarks settlement-index constituent; the original Bybit
venue is geo-blocked from US IPs)::

    <capture_dir>/<SYMBOL>_<YYYY-MM-DD>_book.parquet
    <capture_dir>/<SYMBOL>_<YYYY-MM-DD>_trades.parquet

This module is the *prediction-path* reader: file reads only, ZERO
network calls. It provides:

- :func:`read_latest_book` — the newest full orderbook snapshot for a
  symbol, converted to the :class:`sibyl.markets.base.OrderBook` shape
  that :class:`~sibyl.domains.crypto.features.lob_features.LOBFeatureExtractor`
  consumes. Staleness-guarded: a snapshot older than ``max_age_s``
  returns ``None`` (→ the LOB feature family goes NaN — never trade on
  a stale book).
- :func:`read_recent_trades` — captured public prints in a lookback
  window, as :class:`~sibyl.domains.crypto.data.bar_aggregators.Trade`
  ticks for the dollar-bar aggregators.
- :func:`load_lob_context` — the context-slice assembler the crypto
  plugin calls: ``{"lob_books": {asset: OrderBook}, "dollar_bar_data":
  {...}}`` with each key present only when fresh data exists.

Unit conversions (CEX USD book → prediction-market ``OrderBook``):

- ``price_cents = round(price_usd * 100)`` — money stays in integer
  cents per the project convention (a 65 432.10 USD level → 6 543 210).
- ``quantity = round(size_coin * 1e6)`` — micro-coin integer units.
  The LOB shape features are scale-invariant (depth imbalance is a
  ratio; the book slope regresses ``log(q)`` where a constant scale
  shifts the intercept, not the slope) or scale-consistent (curvature),
  so the fixed 1e6 scale is safe as long as it never changes.

HONESTY (S5b): there is no historical LOB corpus. Every feature derived
from these readers is NaN for any sample predating the capture daemon's
first enable — the corpus accrues value FORWARD only. A missing or
stale file yields an absent slice (→ NaN features), never a guess.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from sibyl.domains.crypto.data.bar_aggregators import (
    DollarBarAggregator,
    Trade,
    compute_dollar_bar_features,
    compute_scof_features,
)
from sibyl.markets.base import OrderBook, OrderBookLevel

logger = logging.getLogger(__name__)

DEFAULT_CAPTURE_DIR = Path("data/lob/kraken")

#: Kalshi crypto assets → capture symbols (Kraken spot pairs).
CAPTURE_SYMBOLS = {"BTC": "XBTUSD", "ETH": "ETHUSD"}

#: Default staleness bound for the latest-book slice (seconds). A 10s
#: poll cadence + 30s flush interval means a healthy capturer is at most
#: ~40s behind; 120s of slack tolerates a flush hiccup without ever
#: feeding a meaningfully stale book to the extractor.
DEFAULT_MAX_LOB_AGE_S = 120.0

#: Lookback window for the dollar-bar trade slice (seconds).
DEFAULT_TRADES_LOOKBACK_S = 6 * 3600.0

#: Per-asset dollar-bar thresholds (USD of traded notional per bar).
_DOLLAR_BAR_THRESHOLD_USD = {"BTC": 1_000_000.0, "ETH": 250_000.0}
_DOLLAR_BAR_DEFAULT_THRESHOLD_USD = 250_000.0

#: Integer scale for OrderBookLevel.quantity (micro-coin units).
_QTY_SCALE = 1_000_000


def _candidate_files(capture_dir: Path, symbol: str, kind: str, now: datetime) -> list[Path]:
    """Per-day files that can contain data near ``now`` (today + yesterday UTC)."""
    dates = [now.strftime("%Y-%m-%d"), (now - timedelta(days=1)).strftime("%Y-%m-%d")]
    return [capture_dir / f"{symbol}_{d}_{kind}.parquet" for d in dates]


def _read_filtered(path: Path, cutoff_ns: int, *, snapshots_only: bool) -> Any:
    """Read a capture parquet with a ts_ns lower bound; None on any failure."""
    filters: list[tuple[str, str, Any]] = [("ts_ns", ">=", cutoff_ns)]
    if snapshots_only:
        filters.append(("update_type", "=", "snapshot"))
    try:
        return pq.read_table(path, filters=filters)
    except Exception:  # noqa: BLE001 - corrupt/partial file must not break prediction
        logger.debug("Failed to read LOB capture file %s", path, exc_info=True)
        return None


def read_latest_book(
    capture_dir: Path,
    symbol: str,
    *,
    now: datetime | None = None,
    max_age_s: float = DEFAULT_MAX_LOB_AGE_S,
) -> OrderBook | None:
    """Return the newest captured orderbook snapshot for ``symbol``.

    Only rows with ``update_type == "snapshot"`` are considered (the REST
    capture path emits full snapshots; WS delta rows are ignored rather
    than replayed). Returns ``None`` when no snapshot newer than
    ``max_age_s`` exists — the staleness guard that makes the derived
    features NaN instead of quietly stale.
    """
    now = now or datetime.now(UTC)
    cutoff_ns = int((now.timestamp() - max_age_s) * 1e9)
    best_ts_ns = -1
    best_table: Any = None
    for path in _candidate_files(capture_dir, symbol, "book", now):
        if not path.exists():
            continue
        table = _read_filtered(path, cutoff_ns, snapshots_only=True)
        if table is None or table.num_rows == 0:
            continue
        file_max = max(table.column("ts_ns").to_pylist())
        if file_max > best_ts_ns:
            best_ts_ns = file_max
            best_table = table
    if best_table is None or best_ts_ns < 0:
        return None
    return _book_from_table(best_table, best_ts_ns, symbol)


def _book_from_table(table: Any, ts_ns: int, symbol: str) -> OrderBook | None:
    """Assemble the ``ts_ns`` snapshot's rows from ``table`` into an OrderBook."""
    bids: list[OrderBookLevel] = []
    asks: list[OrderBookLevel] = []
    rows = table.to_pylist()
    for row in rows:
        if row["ts_ns"] != ts_ns:
            continue
        size = float(row["size"])
        if size <= 0:  # size=0 = removed level (delta semantics); never in a book
            continue
        qty = int(round(size * _QTY_SCALE))
        if qty <= 0:
            continue
        level = OrderBookLevel(
            price_cents=int(round(float(row["price"]) * 100)),
            quantity=qty,
        )
        if row["side"] == "bid":
            bids.append(level)
        elif row["side"] == "ask":
            asks.append(level)
    if not bids and not asks:
        return None
    bids.sort(key=lambda lv: lv.price_cents, reverse=True)
    asks.sort(key=lambda lv: lv.price_cents)
    return OrderBook(
        contract_id=f"CEX-LOB-{symbol}",
        yes_bids=bids,
        yes_asks=asks,
        timestamp=datetime.fromtimestamp(ts_ns / 1e9, tz=UTC),
    )


def read_book_at(
    capture_dir: Path,
    symbol: str,
    *,
    at: datetime,
    tolerance_s: float,
) -> OrderBook | None:
    """Snapshot NEAREST ``at`` within ``±tolerance_s``, or None.

    The contemporaneous complement to :func:`read_latest_book`, which bounds
    only the LOWER side (newest snapshot with ``ts >= now − max_age``) — with
    ``now`` set to a historical reference timestamp that silently returns a
    book from arbitrarily far AFTER it. Built for the basis-harvest BRR
    tracking-gate amendment (#1805): the deviation must be measured against
    the book at the reference print's OWN timestamp, never the live book.
    Ties on distance break toward the earlier snapshot (deterministic).

    ``at`` must be timezone-aware (a naive datetime would shift the window by
    the host's UTC offset). ``tolerance_s`` must be < 12 h — the per-day file
    iteration below covers the window via ``_candidate_files(at + tolerance)``
    (that day + the prior day), an invariant that silently breaks for wider
    windows (panel of #1806). Bounds are computed in INTEGER nanoseconds
    (float epoch math quantizes to ~256 ns at 2026 epochs — immaterial at
    120 s, but boundary inclusivity should be exact, matching the parquet's
    int64 ``ts_ns`` and the integer-cents house ethos).
    """
    if at.tzinfo is None:
        raise ValueError("read_book_at requires a timezone-aware 'at'")
    if not 0 <= tolerance_s < 43_200:
        raise ValueError(f"tolerance_s must be in [0, 43200), got {tolerance_s}")
    at_utc = at.astimezone(UTC)
    delta = at_utc - datetime(1970, 1, 1, tzinfo=UTC)
    at_ns = (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000
    tol_ns = round(tolerance_s * 1e9)
    lo_ns = at_ns - tol_ns
    hi_ns = at_ns + tol_ns
    best_ts_ns = -1
    best_table: Any = None
    for path in _candidate_files(
        capture_dir, symbol, "book", at_utc + timedelta(seconds=tolerance_s)
    ):
        if not path.exists():
            continue
        table = _read_filtered(path, lo_ns, snapshots_only=True)
        if table is None or table.num_rows == 0:
            continue
        in_window = [t for t in set(table.column("ts_ns").to_pylist()) if t <= hi_ns]
        if not in_window:
            continue
        cand = min(in_window, key=lambda t: (abs(t - at_ns), t))
        if best_ts_ns < 0 or (abs(cand - at_ns), cand) < (abs(best_ts_ns - at_ns), best_ts_ns):
            best_ts_ns = cand
            best_table = table
    if best_table is None or best_ts_ns < 0:
        return None
    return _book_from_table(best_table, best_ts_ns, symbol)


def read_recent_trades(
    capture_dir: Path,
    symbol: str,
    *,
    now: datetime | None = None,
    lookback_s: float = DEFAULT_TRADES_LOOKBACK_S,
) -> list[Trade]:
    """Return captured public prints within ``lookback_s``, time-ascending."""
    now = now or datetime.now(UTC)
    cutoff_ns = int((now.timestamp() - lookback_s) * 1e9)
    trades: list[Trade] = []
    for path in _candidate_files(capture_dir, symbol, "trades", now):
        if not path.exists():
            continue
        table = _read_filtered(path, cutoff_ns, snapshots_only=False)
        if table is None or table.num_rows == 0:
            continue
        for row in table.to_pylist():
            trades.append(
                Trade(
                    timestamp=float(row["ts_ns"]) / 1e9,
                    price=float(row["price"]),
                    amount=float(row["size"]),
                    direction="buy" if row["side"] == "buy" else "sell",
                )
            )
    trades.sort(key=lambda t: t.timestamp)
    return trades


def load_lob_context(
    asset: str,
    *,
    as_of: datetime,
    capture_dir: Path | None = None,
    max_age_s: float = DEFAULT_MAX_LOB_AGE_S,
    trades_lookback_s: float = DEFAULT_TRADES_LOOKBACK_S,
) -> dict[str, Any]:
    """Assemble the LOB context slice for the crypto plugin.

    Returns any of (each key present only when fresh data exists):

    - ``lob_books``: ``{asset: OrderBook}`` — latest fresh snapshot.
    - ``dollar_bar_data``: dollar-bar + SCOF features computed from the
      captured public-trade stream. This is the live-path producer that
      the ``dollar_bar_*`` extractor family never had (its input was
      only wired in training-sample generation) — it forward-fixes
      ``dollar_bar_buy_imbalance`` et al. from the capture corpus.

    Fail-soft: unknown asset, missing capture dir, stale or corrupt
    files all yield an empty dict → the extractor NaN-fills. Never
    fabricates.
    """
    symbol = CAPTURE_SYMBOLS.get(asset)
    if symbol is None:
        return {}
    capture_dir = capture_dir or DEFAULT_CAPTURE_DIR
    ctx: dict[str, Any] = {}

    book = read_latest_book(capture_dir, symbol, now=as_of, max_age_s=max_age_s)
    if book is not None:
        ctx["lob_books"] = {asset: book}

    trades = read_recent_trades(capture_dir, symbol, now=as_of, lookback_s=trades_lookback_s)
    if trades:
        threshold = _DOLLAR_BAR_THRESHOLD_USD.get(asset, _DOLLAR_BAR_DEFAULT_THRESHOLD_USD)
        aggregator = DollarBarAggregator(threshold_usd=threshold)
        bars = aggregator.process_trades(trades)
        if bars:
            ctx["dollar_bar_data"] = {
                **compute_dollar_bar_features(bars),
                **compute_scof_features(bars),
            }
    return ctx

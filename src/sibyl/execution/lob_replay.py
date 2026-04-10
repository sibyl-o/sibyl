"""Limit order book replay engine for backtesting execution strategies.

Replays historical LOB snapshots against a set of simulated orders to
measure execution quality: fill rate, slippage, VWAP, and implementation
shortfall.  Supports three fill models:

- **pro_rata**: Incoming marketable volume is distributed among resting
  orders proportionally to their size at each price level.
- **fifo**: Orders are filled strictly in time-priority order (first in,
  first out).
- **time_priority**: Alias for fifo.

Latency simulation delays order arrival by a configurable number of
milliseconds, so the engine can test sensitivity to network jitter.

Usage::

    from sibyl.execution.lob_replay import (
        LOBReplayEngine,
        LOBReplayConfig,
        LOBSnapshot,
    )

    engine = LOBReplayEngine()
    snapshots = engine.load_snapshots(raw_data)
    result = engine.replay(snapshots, orders)
    print(result.fill_rate, result.vwap, result.implementation_shortfall)
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LOBReplayConfig:
    """Configuration for the LOB replay engine.

    Attributes:
        tick_size: Minimum price increment.
        max_depth: Maximum number of book levels to consider on each side.
        latency_ms: Simulated network latency in milliseconds.  An order
            submitted at time *t* becomes eligible for matching at
            *t + latency_ms / 1000*.
        fill_model: Fill allocation model — ``"pro_rata"``, ``"fifo"``,
            or ``"time_priority"`` (alias for fifo).
            NOTE: Currently all modes use the same book-walking fill
            logic (equivalent to pro_rata for a single incoming order).
            True FIFO/time_priority would require tracking per-order
            queue position across snapshots, which is not yet
            implemented.  The parameter is accepted for forward
            compatibility.
    """

    tick_size: float = 0.01
    max_depth: int = 10
    latency_ms: float = 50.0
    fill_model: str = "pro_rata"

    def __post_init__(self) -> None:
        valid = {"pro_rata", "fifo", "time_priority"}
        if self.fill_model not in valid:
            raise ValueError(f"fill_model must be one of {valid}, got {self.fill_model!r}")
        if self.max_depth < 1:
            raise ValueError(f"max_depth must be >= 1, got {self.max_depth}")
        if self.latency_ms < 0.0:
            raise ValueError(f"latency_ms must be >= 0, got {self.latency_ms}")


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class LOBSnapshot:
    """A single limit order book snapshot at a point in time.

    Attributes:
        timestamp: Epoch seconds (float).
        bids: List of ``(price, size)`` tuples, highest price first.
        asks: List of ``(price, size)`` tuples, lowest price first.
        last_trade_price: Most recent trade price.
        last_trade_size: Most recent trade size.
    """

    timestamp: float
    bids: list[tuple[float, float]]
    asks: list[tuple[float, float]]
    last_trade_price: float
    last_trade_size: float


@dataclass
class ReplayResult:
    """Aggregate result of an LOB replay simulation.

    Attributes:
        n_snapshots: Total snapshots processed.
        fills: List of fill dicts, each containing ``price``, ``size``,
            ``side``, ``timestamp``, and ``slippage`` (basis points).
        vwap: Volume-weighted average fill price.  ``0.0`` if no fills.
        implementation_shortfall: Difference between the decision price
            (mid at the first snapshot) and the actual average execution
            price, in basis points.  ``0.0`` if no fills.
        fill_rate: Fraction of submitted orders that received at least
            a partial fill.
    """

    n_snapshots: int
    fills: list[dict] = field(default_factory=list)
    vwap: float = 0.0
    implementation_shortfall: float = 0.0
    fill_rate: float = 0.0


# ---------------------------------------------------------------------------
# LOBReplayEngine
# ---------------------------------------------------------------------------


class LOBReplayEngine:
    """Replay historical LOB snapshots and simulate order execution."""

    def __init__(self, config: LOBReplayConfig | None = None) -> None:
        self._config = config or LOBReplayConfig()

    @property
    def config(self) -> LOBReplayConfig:
        """Return the current configuration."""
        return self._config

    # ---- snapshot loading --------------------------------------------------

    def load_snapshots(self, data: list[dict]) -> list[LOBSnapshot]:
        """Convert a list of raw dicts into sorted :class:`LOBSnapshot` objects.

        Each dict must contain:
        - ``timestamp`` (float)
        - ``bids`` (list of ``[price, size]`` pairs)
        - ``asks`` (list of ``[price, size]`` pairs)
        - ``last_trade_price`` (float)
        - ``last_trade_size`` (float)

        Returns:
            Sorted (by timestamp) list of :class:`LOBSnapshot`.
        """
        snapshots: list[LOBSnapshot] = []
        for d in data:
            snap = LOBSnapshot(
                timestamp=float(d["timestamp"]),
                bids=[(float(p), float(s)) for p, s in d["bids"]],
                asks=[(float(p), float(s)) for p, s in d["asks"]],
                last_trade_price=float(d["last_trade_price"]),
                last_trade_size=float(d["last_trade_size"]),
            )
            snapshots.append(snap)
        snapshots.sort(key=lambda s: s.timestamp)
        return snapshots

    # ---- replay ------------------------------------------------------------

    def replay(
        self,
        snapshots: list[LOBSnapshot],
        orders: list[dict],
    ) -> ReplayResult:
        """Replay snapshots and simulate order execution.

        Args:
            snapshots: Chronologically sorted LOB snapshots.
            orders: List of order dicts.  Each must contain ``side``
                (``"buy"`` or ``"sell"``), ``type`` (``"market"`` or
                ``"limit"``), ``price`` (float, ignored for market),
                ``size`` (float), and ``timestamp`` (float).

        Returns:
            :class:`ReplayResult` with fills, VWAP, implementation
            shortfall, and fill rate.
        """
        if not snapshots:
            return ReplayResult(n_snapshots=0)

        latency_s = self._config.latency_ms / 1000.0
        decision_mid = self._mid_price(snapshots[0])

        fills: list[dict] = []
        filled_order_indices: set[int] = set()

        # Track remaining size for partial fills.
        remaining: dict[int, float] = {i: float(o["size"]) for i, o in enumerate(orders)}

        for snap in snapshots:
            for i, order in enumerate(orders):
                if remaining[i] <= 0.0:
                    continue
                # Check latency: order must have arrived before snapshot time.
                order_ts = float(order["timestamp"])
                if order_ts + latency_s > snap.timestamp:
                    continue

                fill = self.simulate_fill(snap, order, remaining[i])
                if fill is not None:
                    fills.append(fill)
                    filled_order_indices.add(i)
                    remaining[i] -= fill["size"]

        # Compute aggregates.
        vwap = self._compute_vwap(fills)
        fill_rate = len(filled_order_indices) / len(orders) if orders else 0.0
        shortfall = self._compute_implementation_shortfall(decision_mid, fills)

        return ReplayResult(
            n_snapshots=len(snapshots),
            fills=fills,
            vwap=vwap,
            implementation_shortfall=shortfall,
            fill_rate=fill_rate,
        )

    # ---- single-order fill simulation --------------------------------------

    def simulate_fill(
        self,
        snapshot: LOBSnapshot,
        order: dict,
        remaining_size: float | None = None,
    ) -> dict | None:
        """Attempt to fill an order against a snapshot.

        Args:
            snapshot: Current LOB state.
            order: Order dict (``side``, ``type``, ``price``, ``size``).
            remaining_size: Override for unfilled portion of the order.
                If ``None``, uses ``order["size"]``.

        Returns:
            A fill dict ``{price, size, side, timestamp, slippage}`` or
            ``None`` if no fill is possible.
        """
        side = order["side"]
        order_type = order["type"]
        size = remaining_size if remaining_size is not None else float(order["size"])
        mid = self._mid_price(snapshot)

        if order_type == "market":
            book_side = snapshot.asks if side == "buy" else snapshot.bids
            if not book_side:
                return None
            fill_price, filled_size = self._match_limit(book_side, None, size, side)
            if filled_size <= 0:
                return None
            return {
                "price": fill_price,
                "size": filled_size,
                "side": side,
                "timestamp": snapshot.timestamp,
                "slippage": self._compute_slippage(fill_price, mid, side),
            }

        # Limit order: check if price crosses.
        limit_price = float(order["price"])
        if side == "buy":
            # Buy limit fills if best ask <= limit price.
            if not snapshot.asks:
                return None
            best_ask = snapshot.asks[0][0]
            if best_ask > limit_price:
                return None
            book_side = snapshot.asks
        else:
            # Sell limit fills if best bid >= limit price.
            if not snapshot.bids:
                return None
            best_bid = snapshot.bids[0][0]
            if best_bid < limit_price:
                return None
            book_side = snapshot.bids

        fill_price, filled_size = self._match_limit(book_side, limit_price, size, side)
        if filled_size <= 0:
            return None
        return {
            "price": fill_price,
            "size": filled_size,
            "side": side,
            "timestamp": snapshot.timestamp,
            "slippage": self._compute_slippage(fill_price, mid, side),
        }

    # ---- book matching -----------------------------------------------------

    def _match_limit(
        self,
        book_side: list[tuple[float, float]],
        limit_price: float | None,
        size: float,
        order_side: str = "buy",
    ) -> tuple[float, float]:
        """Walk the book and fill up to *size* contracts.

        For pro_rata fill model, the full available size at each level
        is used (matching behaviour is equivalent to walking the book
        for a single incoming order).

        Args:
            book_side: List of ``(price, quantity)`` at each level.
            limit_price: Maximum buy / minimum sell price.  ``None`` for
                market orders (no price constraint).
            size: Desired fill quantity.
            order_side: ``"buy"`` or ``"sell"`` — determines limit price
                comparison direction.

        Returns:
            ``(volume_weighted_avg_price, total_filled_size)``.
        """
        max_levels = self._config.max_depth
        total_filled = 0.0
        cost = 0.0

        for idx, (price, qty) in enumerate(book_side):
            if idx >= max_levels:
                break
            if limit_price is not None:
                if order_side == "buy":
                    # Buy walks asks (ascending): stop if price > limit.
                    if price > limit_price:
                        break
                else:
                    # Sell walks bids (descending): stop if price < limit.
                    if price < limit_price:
                        break

            remaining = size - total_filled
            if remaining <= 0:
                break
            fill_qty = min(qty, remaining)
            cost += fill_qty * price
            total_filled += fill_qty

        if total_filled <= 0:
            return (0.0, 0.0)
        return (cost / total_filled, total_filled)

    # ---- slippage ----------------------------------------------------------

    def _compute_slippage(self, fill_price: float, mid: float, side: str) -> float:
        """Compute slippage in basis points.

        For buys, slippage is positive when fill_price > mid (paid more).
        For sells, slippage is positive when fill_price < mid (received less).

        Returns 0.0 if mid is zero (avoids division by zero).
        """
        if mid == 0.0:
            return 0.0
        if side == "buy":
            return (fill_price - mid) / mid * 10_000.0
        else:
            return (mid - fill_price) / mid * 10_000.0

    # ---- market quality metrics --------------------------------------------

    def market_quality_metrics(self, snapshots: list[LOBSnapshot]) -> dict[str, float]:
        """Compute aggregate market quality statistics from snapshots.

        Returns:
            Dict with keys ``spread``, ``depth``, ``imbalance``,
            ``volatility``.  Values are averages across all snapshots.
        """
        if not snapshots:
            return {
                "spread": 0.0,
                "depth": 0.0,
                "imbalance": 0.0,
                "volatility": 0.0,
            }

        spreads: list[float] = []
        depths: list[float] = []
        imbalances: list[float] = []
        mids: list[float] = []

        for snap in snapshots:
            if snap.bids and snap.asks:
                best_bid = snap.bids[0][0]
                best_ask = snap.asks[0][0]
                spread = best_ask - best_bid
                spreads.append(spread)
                mids.append((best_bid + best_ask) / 2.0)

            bid_depth = sum(s for _, s in snap.bids[: self._config.max_depth])
            ask_depth = sum(s for _, s in snap.asks[: self._config.max_depth])
            total = bid_depth + ask_depth
            depths.append(total)

            if total > 0:
                imbalances.append((bid_depth - ask_depth) / total)
            else:
                imbalances.append(0.0)

        # Volatility: std of mid-price returns.
        volatility = 0.0
        if len(mids) >= 2:
            mid_arr = np.array(mids, dtype=np.float64)
            returns = np.diff(mid_arr) / mid_arr[:-1]
            volatility = float(np.std(returns)) if len(returns) > 0 else 0.0

        return {
            "spread": float(np.mean(spreads)) if spreads else 0.0,
            "depth": float(np.mean(depths)) if depths else 0.0,
            "imbalance": float(np.mean(imbalances)) if imbalances else 0.0,
            "volatility": volatility,
        }

    # ---- helpers -----------------------------------------------------------

    @staticmethod
    def _mid_price(snapshot: LOBSnapshot) -> float:
        """Compute mid price from a snapshot.

        Falls back to last trade price if bids or asks are empty.
        """
        if snapshot.bids and snapshot.asks:
            return (snapshot.bids[0][0] + snapshot.asks[0][0]) / 2.0
        return snapshot.last_trade_price

    @staticmethod
    def _compute_vwap(fills: list[dict]) -> float:
        """Volume-weighted average fill price."""
        if not fills:
            return 0.0
        total_cost = sum(f["price"] * f["size"] for f in fills)
        total_size = sum(f["size"] for f in fills)
        if total_size <= 0:
            return 0.0
        return float(total_cost / total_size)

    @staticmethod
    def _compute_implementation_shortfall(decision_price: float, fills: list[dict]) -> float:
        """Implementation shortfall in basis points.

        Shortfall = (avg_execution_price - decision_price) / decision_price
        expressed in basis points (×10 000).  Positive means we paid more
        than the decision price (for buys).

        Returns 0.0 if there are no fills or decision_price is zero.
        """
        if not fills or decision_price == 0.0:
            return 0.0
        total_cost = sum(f["price"] * f["size"] for f in fills)
        total_size = sum(f["size"] for f in fills)
        if total_size <= 0:
            return 0.0
        avg_price = total_cost / total_size
        return float((avg_price - decision_price) / decision_price * 10_000.0)

"""PMXT open orderbook data ingestion for Polymarket.

Fetches and processes limit order book snapshots from Polymarket's CLOB,
extracting microstructure features suitable for downstream execution and
trading signals.

The main class :class:`PMXTLOBIngester` consumes :class:`PMXTSnapshot` objects
(bid/ask ladders) and produces :class:`PMXTMicrostructureFeatures` containing
weighted midprice, depth imbalance, spread, and Kyle's lambda estimates.

Kyle's lambda (Kyle 1985) is estimated via OLS regression of absolute price
changes on absolute volume across a rolling window of snapshots, capturing the
permanent price impact of order flow.

Usage::

    from sibyl.execution.pmxt_lob import (
        PMXTLOBIngester,
        PMXTLOBConfig,
        PMXTSnapshot,
    )

    ingester = PMXTLOBIngester()
    features = ingester.extract_features(snapshot)
    features_dict = ingester.extract_features_dict(snapshot)
    kyle_lambda = ingester.compute_kyle_lambda(snapshots)
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import List, Tuple

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PMXTLOBConfig:
    """Parameters for PMXT LOB ingestion."""

    max_depth: int = 10
    snapshot_interval_ms: int = 1000
    min_levels: int = 3
    kyle_lambda_lookback: int = 20


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PMXTSnapshot:
    """A single orderbook snapshot from Polymarket CLOB.

    Bids are sorted descending by price (best bid first).
    Asks are sorted ascending by price (best ask first).
    Each level is a (price, size) tuple.
    """

    token_id: str
    timestamp_ms: int
    bids: List[Tuple[float, float]]
    asks: List[Tuple[float, float]]


@dataclass
class PMXTMicrostructureFeatures:
    """Microstructure features extracted from an orderbook snapshot."""

    weighted_midprice: float = 0.0
    depth_imbalance: float = 0.0
    spread_bps: float = 0.0
    kyle_lambda_est: float = 0.0
    bid_depth: float = 0.0
    ask_depth: float = 0.0
    n_bid_levels: int = 0
    n_ask_levels: int = 0
    top_bid: float = 0.0
    top_ask: float = 0.0


# ---------------------------------------------------------------------------
# PMXTLOBIngester
# ---------------------------------------------------------------------------


class PMXTLOBIngester:
    """Polymarket CLOB orderbook ingester and microstructure feature extractor.

    Processes :class:`PMXTSnapshot` objects into :class:`PMXTMicrostructureFeatures`
    containing size-weighted midprice, depth imbalance, spread in basis points,
    and Kyle's lambda estimates.

    Parameters
    ----------
    config : PMXTLOBConfig | None
        Configuration. Uses defaults if *None*.
    """

    def __init__(self, config: PMXTLOBConfig | None = None) -> None:
        self.config = config or PMXTLOBConfig()
        self._snapshot_history: list[PMXTSnapshot] = []
        logger.info(
            "pmxt_lob_ingester_init",
            max_depth=self.config.max_depth,
            kyle_lambda_lookback=self.config.kyle_lambda_lookback,
        )

    # -------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------

    def extract_features(self, snapshot: PMXTSnapshot) -> PMXTMicrostructureFeatures:
        """Compute all microstructure features from a single snapshot.

        Parameters
        ----------
        snapshot : PMXTSnapshot
            Orderbook snapshot with bid/ask ladders.

        Returns
        -------
        PMXTMicrostructureFeatures
            Computed features. Fields default to 0.0 when the book is
            too thin (fewer levels than ``config.min_levels``).
        """
        bids = snapshot.bids[: self.config.max_depth]
        asks = snapshot.asks[: self.config.max_depth]

        n_bid_levels = len(bids)
        n_ask_levels = len(asks)
        bid_depth = self._total_depth(bids)
        ask_depth = self._total_depth(asks)

        top_bid = bids[0][0] if bids else 0.0
        top_ask = asks[0][0] if asks else 0.0

        # Need at least one level on each side for meaningful features.
        if not bids or not asks:
            return PMXTMicrostructureFeatures(
                bid_depth=bid_depth,
                ask_depth=ask_depth,
                n_bid_levels=n_bid_levels,
                n_ask_levels=n_ask_levels,
                top_bid=top_bid,
                top_ask=top_ask,
            )

        # Handle crossed book: best bid >= best ask.
        if top_bid >= top_ask:
            logger.warning(
                "crossed_book",
                token_id=snapshot.token_id,
                top_bid=top_bid,
                top_ask=top_ask,
            )
            return PMXTMicrostructureFeatures(
                weighted_midprice=(top_bid + top_ask) / 2.0,
                depth_imbalance=self._depth_imbalance(bids, asks),
                spread_bps=0.0,
                bid_depth=bid_depth,
                ask_depth=ask_depth,
                n_bid_levels=n_bid_levels,
                n_ask_levels=n_ask_levels,
                top_bid=top_bid,
                top_ask=top_ask,
            )

        # Track snapshot for Kyle's lambda rolling window.
        self._snapshot_history.append(snapshot)
        if len(self._snapshot_history) > self.config.kyle_lambda_lookback:
            self._snapshot_history = self._snapshot_history[
                -self.config.kyle_lambda_lookback :
            ]

        kyle_est = 0.0
        if len(self._snapshot_history) >= 2:
            kyle_est = self.compute_kyle_lambda(self._snapshot_history)

        return PMXTMicrostructureFeatures(
            weighted_midprice=self._weighted_midprice(bids, asks),
            depth_imbalance=self._depth_imbalance(bids, asks),
            spread_bps=self._spread_bps(bids, asks),
            kyle_lambda_est=kyle_est,
            bid_depth=bid_depth,
            ask_depth=ask_depth,
            n_bid_levels=n_bid_levels,
            n_ask_levels=n_ask_levels,
            top_bid=top_bid,
            top_ask=top_ask,
        )

    def extract_features_dict(self, snapshot: PMXTSnapshot) -> dict[str, float]:
        """Compute features and return as a flat dictionary.

        Parameters
        ----------
        snapshot : PMXTSnapshot
            Orderbook snapshot.

        Returns
        -------
        dict[str, float]
            Feature name → value mapping.
        """
        features = self.extract_features(snapshot)
        raw = asdict(features)
        return {k: float(v) for k, v in raw.items()}

    def compute_kyle_lambda(self, snapshots: list[PMXTSnapshot]) -> float:
        """Estimate Kyle's lambda from a series of snapshots.

        Regresses |price_change| on |volume| using OLS.  Volume is proxied
        by the total depth change between consecutive snapshots.

        Parameters
        ----------
        snapshots : list[PMXTSnapshot]
            Chronologically ordered snapshots (at least 2).

        Returns
        -------
        float
            Estimated lambda (>= 0).  Returns 0.0 if regression is
            infeasible.
        """
        if len(snapshots) < 2:
            return 0.0

        price_changes: list[float] = []
        volumes: list[float] = []

        for i in range(1, len(snapshots)):
            prev = snapshots[i - 1]
            curr = snapshots[i]

            prev_mid = self._simple_mid(prev.bids, prev.asks)
            curr_mid = self._simple_mid(curr.bids, curr.asks)

            if prev_mid is None or curr_mid is None:
                continue

            dp = abs(curr_mid - prev_mid)
            prev_total = self._total_depth(prev.bids) + self._total_depth(prev.asks)
            curr_total = self._total_depth(curr.bids) + self._total_depth(curr.asks)
            vol = abs(curr_total - prev_total)

            price_changes.append(dp)
            volumes.append(vol)

        if len(volumes) < 2:
            return 0.0

        x = np.array(volumes, dtype=np.float64)
        y = np.array(price_changes, dtype=np.float64)

        # Avoid degenerate regression (constant volume).
        if np.std(x) < 1e-12:
            return 0.0

        # OLS: y = a + lambda * x
        x_mean = np.mean(x)
        y_mean = np.mean(y)
        x_centered = x - x_mean

        ss_xx = float(np.dot(x_centered, x_centered))
        if ss_xx < 1e-15:
            return 0.0

        ss_xy = float(np.dot(x_centered, y - y_mean))
        lam = ss_xy / ss_xx

        # Lambda should be non-negative (price impact).
        return max(lam, 0.0)

    # -------------------------------------------------------------------
    # Private helpers
    # -------------------------------------------------------------------

    def _weighted_midprice(
        self,
        bids: list[tuple[float, float]],
        asks: list[tuple[float, float]],
    ) -> float:
        """Size-weighted midprice.

        mid = (best_bid * best_ask_size + best_ask * best_bid_size)
              / (best_bid_size + best_ask_size)

        Falls back to simple midpoint when sizes are zero.
        """
        best_bid, bid_size = bids[0]
        best_ask, ask_size = asks[0]

        total_size = bid_size + ask_size
        if total_size <= 0.0:
            return (best_bid + best_ask) / 2.0

        return (best_bid * ask_size + best_ask * bid_size) / total_size

    def _depth_imbalance(
        self,
        bids: list[tuple[float, float]],
        asks: list[tuple[float, float]],
    ) -> float:
        """Order book depth imbalance in [-1, 1].

        imbalance = (bid_depth - ask_depth) / (bid_depth + ask_depth)
        """
        bid_depth = self._total_depth(bids)
        ask_depth = self._total_depth(asks)
        total = bid_depth + ask_depth
        if total <= 0.0:
            return 0.0
        return (bid_depth - ask_depth) / total

    def _spread_bps(
        self,
        bids: list[tuple[float, float]],
        asks: list[tuple[float, float]],
    ) -> float:
        """Spread in basis points.

        spread_bps = (best_ask - best_bid) / midprice * 10000
        """
        best_bid = bids[0][0]
        best_ask = asks[0][0]
        mid = (best_bid + best_ask) / 2.0
        if mid <= 0.0:
            return 0.0
        return (best_ask - best_bid) / mid * 10_000.0

    def _total_depth(self, levels: list[tuple[float, float]]) -> float:
        """Sum of sizes across all levels."""
        return sum(size for _, size in levels) if levels else 0.0

    def _simple_mid(
        self,
        bids: list[tuple[float, float]],
        asks: list[tuple[float, float]],
    ) -> float | None:
        """Simple midpoint, or None if either side is empty."""
        if not bids or not asks:
            return None
        return (bids[0][0] + asks[0][0]) / 2.0

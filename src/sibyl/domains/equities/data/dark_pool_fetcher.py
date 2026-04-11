"""Fetch dark pool (off-exchange) print data from Unusual Whales.

Dark pools represent ~40% of US equity volume.  Sibyl previously had
zero dark pool coverage.  This fetcher provides per-ticker prints with
NBBO bid/ask for Lee-Ready trade classification.

Endpoint:
    GET /darkpool/{ticker}

Each print includes: price, size, nbbo_bid, nbbo_ask, tracking_timestamp.

Usage:
    client = UnusualWhalesClient()
    fetcher = DarkPoolFetcher(client=client)
    prints = await fetcher.fetch("AAPL")
    signals = DarkPoolFetcher.compute_dark_pool_signals(prints, avg_daily_volume=5_000_000)
"""

from __future__ import annotations

import logging
import math
from datetime import datetime

import numpy as np

logger = logging.getLogger(__name__)

NAN = float("nan")

# Block trade threshold: prints above this size are classified as block trades.
_BLOCK_SIZE_THRESHOLD = 10_000


class DarkPoolFetcher:
    """Fetch and classify dark pool prints from Unusual Whales.

    Applies Lee-Ready classification to determine buyer/seller-initiated
    trades based on NBBO midpoint.

    Args:
        client: Shared :class:`UnusualWhalesClient`.  If *None*, a new
                one is created on first use.
    """

    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(
        self,
        ticker: str,
        *,
        limit: int = 500,
    ) -> list[dict]:
        """Fetch dark pool prints for a ticker.

        Args:
            ticker: Stock symbol (e.g. ``"AAPL"``).
            limit: Max prints to return.

        Returns:
            List of normalized print dicts with keys:
            ``date``, ``price``, ``size``, ``nbbo_bid``, ``nbbo_ask``,
            ``side``.  Empty list on error.
        """
        client = self._ensure_client()
        ticker = ticker.upper()

        data = await client.get(f"/darkpool/{ticker}")
        if not data:
            return []

        raw_prints = data.get("data", data) if isinstance(data, dict) else data
        if not isinstance(raw_prints, list):
            logger.warning("Unexpected dark pool response for %s: %s", ticker, type(raw_prints))
            return []

        results = []
        for p in raw_prints[:limit]:
            try:
                price = float(p.get("price", 0))
                size = float(p.get("volume", p.get("size", 0)))
                nbbo_bid = float(p.get("nbbo_bid", 0))
                nbbo_ask = float(p.get("nbbo_ask", 0))

                if price <= 0 or size <= 0:
                    continue

                ts_raw = p.get("tracking_timestamp", p.get("date", p.get("executed_at", "")))
                try:
                    dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                    date_str = dt.strftime("%Y-%m-%d")
                except (ValueError, TypeError):
                    date_str = ""

                side = classify_lee_ready(price, nbbo_bid, nbbo_ask)

                results.append(
                    {
                        "date": date_str,
                        "price": price,
                        "size": size,
                        "nbbo_bid": nbbo_bid,
                        "nbbo_ask": nbbo_ask,
                        "side": side,
                    }
                )
            except (ValueError, TypeError, KeyError):
                continue

        logger.info("dark_pool %s: %d prints fetched", ticker, len(results))
        return results

    @staticmethod
    def compute_dark_pool_signals(
        prints: list[dict],
        avg_daily_volume: float = 0.0,
        history: list[dict] | None = None,
    ) -> dict[str, float]:
        """Compute feature-ready dark pool signals.

        All outputs are suitable for direct injection into the
        :class:`EquitiesFeatureExtractor`.  Returns NaN for any
        feature that cannot be computed (insufficient data).

        Args:
            prints: Recent dark pool prints (from :meth:`fetch`).
            avg_daily_volume: 20-day average daily volume for
                normalization.  If 0, ``dp_volume_pct`` is NaN.
            history: Optional longer history (252 days) for z-score
                and percentile computation.  If *None*, z-score
                features are NaN.

        Returns:
            Dict with 7 feature keys (see module docstring).
        """
        out: dict[str, float] = {
            "dp_volume_pct": NAN,
            "dp_buy_volume_ratio": NAN,
            "dp_buy_volume_zscore": NAN,
            "dp_avg_trade_size_pctile": NAN,
            "dp_premium_discount": NAN,
            "dp_volume_zscore": NAN,
            "dp_block_ratio": NAN,
        }

        if not prints:
            return out

        # --- Core metrics from current prints ---
        total_size = 0.0
        buy_size = 0.0
        sell_size = 0.0
        block_count = 0
        premium_sum = 0.0
        premium_count = 0
        trade_sizes: list[float] = []

        for p in prints:
            size = float(p.get("size", 0))
            if size <= 0:
                continue

            total_size += size
            trade_sizes.append(size)

            side = p.get("side", "unknown")
            if side == "buy":
                buy_size += size
            elif side == "sell":
                sell_size += size

            if size >= _BLOCK_SIZE_THRESHOLD:
                block_count += 1

            # Premium/discount relative to NBBO midpoint
            price = float(p.get("price", 0))
            bid = float(p.get("nbbo_bid", 0))
            ask = float(p.get("nbbo_ask", 0))
            if bid > 0 and ask > 0 and ask > bid:
                mid = (bid + ask) / 2.0
                if mid > 0:
                    premium_sum += (price - mid) / mid
                    premium_count += 1

        if total_size <= 0:
            return out

        # dp_volume_pct: dark pool volume as fraction of total volume
        if avg_daily_volume > 0:
            out["dp_volume_pct"] = total_size / avg_daily_volume

        # dp_buy_volume_ratio: fraction of DP volume that is buy-side
        directional = buy_size + sell_size
        if directional > 0:
            out["dp_buy_volume_ratio"] = buy_size / directional

        # dp_block_ratio: fraction of prints that are block trades
        if trade_sizes:
            out["dp_block_ratio"] = block_count / len(trade_sizes)

        # dp_premium_discount: avg premium/discount to midpoint
        if premium_count > 0:
            out["dp_premium_discount"] = premium_sum / premium_count

        # dp_avg_trade_size_pctile: percentile vs history
        current_avg_size = np.mean(trade_sizes)
        if history:
            historical_avg_sizes = _compute_daily_avg_sizes(history)
            if len(historical_avg_sizes) >= 20:
                pctile = np.sum(np.array(historical_avg_sizes) <= current_avg_size)
                out["dp_avg_trade_size_pctile"] = pctile / len(historical_avg_sizes)

        # dp_buy_volume_zscore + dp_volume_zscore: z-scores vs history
        if history:
            historical_ratios = _compute_daily_buy_ratios(history)
            if len(historical_ratios) >= 20 and not math.isnan(out["dp_buy_volume_ratio"]):
                arr = np.array(historical_ratios)
                std = np.std(arr, ddof=1)
                if std > 0:
                    out["dp_buy_volume_zscore"] = (
                        out["dp_buy_volume_ratio"] - np.mean(arr)
                    ) / std

            historical_volumes = _compute_daily_volumes(history)
            if len(historical_volumes) >= 20:
                arr = np.array(historical_volumes)
                std = np.std(arr, ddof=1)
                if std > 0:
                    out["dp_volume_zscore"] = (total_size - np.mean(arr)) / std

        return out

    async def close(self) -> None:
        """Close the underlying client if we created it."""
        if self._client is not None:
            await self._client.close()


# ── Helpers ──────────────────────────────────────────────────


def classify_lee_ready(
    price: float,
    nbbo_bid: float,
    nbbo_ask: float,
) -> str:
    """Classify a trade as buyer- or seller-initiated using Lee-Ready.

    If the trade price is above the NBBO midpoint, it is classified as a
    buy (the buyer paid up).  Below the midpoint means sell (the seller
    accepted a lower price).  At the midpoint, the trade is unclassified.

    Args:
        price: Trade execution price.
        nbbo_bid: National best bid at time of trade.
        nbbo_ask: National best ask at time of trade.

    Returns:
        ``"buy"``, ``"sell"``, or ``"unknown"``.
    """
    if price <= 0 or nbbo_bid <= 0 or nbbo_ask <= 0 or nbbo_ask <= nbbo_bid:
        return "unknown"

    midpoint = (nbbo_bid + nbbo_ask) / 2.0

    if price > midpoint:
        return "buy"
    elif price < midpoint:
        return "sell"
    else:
        return "unknown"


def _compute_daily_buy_ratios(history: list[dict]) -> list[float]:
    """Aggregate history into per-day buy volume ratios."""
    from collections import defaultdict

    daily_buy: dict[str, float] = defaultdict(float)
    daily_total: dict[str, float] = defaultdict(float)

    for p in history:
        date = p.get("date", "")
        size = float(p.get("size", 0))
        if not date or size <= 0:
            continue
        side = p.get("side", "unknown")
        if side == "buy":
            daily_buy[date] += size
        if side in ("buy", "sell"):
            daily_total[date] += size

    ratios = []
    for d in sorted(daily_total.keys()):
        total = daily_total[d]
        if total > 0:
            ratios.append(daily_buy.get(d, 0.0) / total)
    return ratios


def _compute_daily_volumes(history: list[dict]) -> list[float]:
    """Aggregate history into per-day total volumes."""
    from collections import defaultdict

    daily: dict[str, float] = defaultdict(float)
    for p in history:
        date = p.get("date", "")
        size = float(p.get("size", 0))
        if date and size > 0:
            daily[date] += size
    return [daily[d] for d in sorted(daily.keys())]


def _compute_daily_avg_sizes(history: list[dict]) -> list[float]:
    """Aggregate history into per-day average trade sizes."""
    from collections import defaultdict

    daily_sizes: dict[str, list[float]] = defaultdict(list)
    for p in history:
        date = p.get("date", "")
        size = float(p.get("size", 0))
        if date and size > 0:
            daily_sizes[date].append(size)
    return [float(np.mean(daily_sizes[d])) for d in sorted(daily_sizes.keys())]

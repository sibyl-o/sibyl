"""Fetch per-ticker insider flow series from Unusual Whales.

Endpoint: GET /insider/{ticker}/ticker-flow

Complements the existing UWInsiderFetcher which pulls individual
transactions: this endpoint returns daily aggregated flow (premium,
volume, transaction count, unique-insider count, buy/sell direction)
which is friendlier for time-series momentum + cluster-detection
features.

Usage:
    fetcher = UWInsiderTickerFlowFetcher()
    rows = await fetcher.fetch("AAPL", limit=60)
    signals = UWInsiderTickerFlowFetcher.compute_signals(rows)
"""

from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWInsiderTickerFlowFetcher:
    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, ticker: str, *, limit: int = 90) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(
            f"/insider/{ticker.upper()}/ticker-flow",
            params={"limit": str(limit)},
        )
        if not data:
            return []
        raw = data.get("data", [])
        if not isinstance(raw, list):
            return []

        results: list[dict] = []
        for entry in raw:
            results.append(
                {
                    "date": entry.get("date", ""),
                    "buy_sell": str(entry.get("buy_sell", "")).lower(),
                    "premium": _safe_float(entry.get("premium")),
                    "transactions": _safe_int(entry.get("transactions")),
                    "uniq_insiders": _safe_int(entry.get("uniq_insiders")),
                    "volume": _safe_float(entry.get("volume")),
                    "avg_price": _safe_float(entry.get("avg_price")),
                }
            )
        return results

    @staticmethod
    def compute_signals(flows: list[dict]) -> dict[str, float]:
        """Compute 7 daily-flow features.

        Features:
            uw_insiderflow_buy_premium_total: $ premium of all buy days.
            uw_insiderflow_sell_premium_total: $ premium of all sell days.
            uw_insiderflow_buy_sell_premium_ratio: buy_premium / sell_premium.
            uw_insiderflow_avg_uniq_insiders_buy: Mean unique insiders per buy day.
            uw_insiderflow_max_buy_premium_day: Largest single-day buy premium.
            uw_insiderflow_recent_5d_buy_share: Fraction of total buy premium in last 5 rows.
            uw_insiderflow_cluster_day_count: Buy-days with ≥3 unique insiders.
        """
        keys = [
            "uw_insiderflow_buy_premium_total",
            "uw_insiderflow_sell_premium_total",
            "uw_insiderflow_buy_sell_premium_ratio",
            "uw_insiderflow_avg_uniq_insiders_buy",
            "uw_insiderflow_max_buy_premium_day",
            "uw_insiderflow_recent_5d_buy_share",
            "uw_insiderflow_cluster_day_count",
        ]
        out: dict[str, float] = {k: NAN for k in keys}
        if not flows:
            return out

        # API returns descending date — newest first
        buy_rows = [r for r in flows if r["buy_sell"] == "buy"]
        sell_rows = [r for r in flows if r["buy_sell"] == "sell"]

        buy_premium_total = sum(
            r["premium"] for r in buy_rows if not math.isnan(r["premium"])
        )
        sell_premium_total = sum(
            r["premium"] for r in sell_rows if not math.isnan(r["premium"])
        )
        out["uw_insiderflow_buy_premium_total"] = buy_premium_total
        out["uw_insiderflow_sell_premium_total"] = sell_premium_total

        if sell_premium_total > 0:
            out["uw_insiderflow_buy_sell_premium_ratio"] = (
                buy_premium_total / sell_premium_total
            )
        elif buy_premium_total > 0:
            out["uw_insiderflow_buy_sell_premium_ratio"] = 10.0  # cap

        if buy_rows:
            out["uw_insiderflow_avg_uniq_insiders_buy"] = sum(
                r["uniq_insiders"] for r in buy_rows
            ) / len(buy_rows)
            valid_premiums = [r["premium"] for r in buy_rows if not math.isnan(r["premium"])]
            if valid_premiums:
                out["uw_insiderflow_max_buy_premium_day"] = max(valid_premiums)

            recent5 = [r for r in flows[:5] if r["buy_sell"] == "buy"]
            recent5_buy = sum(r["premium"] for r in recent5 if not math.isnan(r["premium"]))
            if buy_premium_total > 0:
                out["uw_insiderflow_recent_5d_buy_share"] = recent5_buy / buy_premium_total

            out["uw_insiderflow_cluster_day_count"] = float(
                sum(1 for r in buy_rows if r["uniq_insiders"] >= 3)
            )

        return out


def _safe_float(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _safe_int(val) -> int:
    if val is None:
        return 0
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return 0

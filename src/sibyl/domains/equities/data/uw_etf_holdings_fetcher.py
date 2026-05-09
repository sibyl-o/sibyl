"""Fetch ETF holdings (composition + weights) from Unusual Whales.

Endpoint: GET /etfs/{ticker}/holdings

Two complementary uses inside Sibyl:
- forward: given a sector ETF (XLK, XLF, ...), inspect the top-N
  holdings + weights to map index-rebalance flows onto specific names
- reverse: given a stock, sum the weights it carries across all sector
  ETFs we ingest, as a proxy for "how much passive flow is this name
  exposed to" — high-weight names move with index rebalances.

Usage:
    fetcher = UWETFHoldingsFetcher()
    rows = await fetcher.fetch("XLK")
    signals = UWETFHoldingsFetcher.compute_signals(rows)
"""

from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)

NAN = float("nan")


class UWETFHoldingsFetcher:
    def __init__(self, client=None) -> None:
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch(self, etf_ticker: str, *, limit: int = 200) -> list[dict]:
        client = self._ensure_client()
        data = await client.get(
            f"/etfs/{etf_ticker.upper()}/holdings",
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
                    "ticker": str(entry.get("ticker", "")).upper(),
                    "name": entry.get("name", ""),
                    "sector": entry.get("sector", ""),
                    "weight": _safe_float(entry.get("weight")),
                    "shares": _safe_float(entry.get("shares")),
                    "close": _safe_float(entry.get("close")),
                    "prev_price": _safe_float(entry.get("prev_price")),
                    "volume": _safe_float(entry.get("volume")),
                    "avg30_volume": _safe_float(entry.get("avg30_volume")),
                    "call_premium": _safe_float(entry.get("call_premium")),
                    "put_premium": _safe_float(entry.get("put_premium")),
                    "bullish_premium": _safe_float(entry.get("bullish_premium")),
                    "bearish_premium": _safe_float(entry.get("bearish_premium")),
                    "type": entry.get("type", "stock"),
                }
            )
        return results

    @staticmethod
    def compute_signals(holdings: list[dict]) -> dict[str, float]:
        """Compute 6 ETF-composition features at the ETF level.

        Features:
            uw_etf_holdings_count: Number of holdings (size proxy).
            uw_etf_top10_weight: Sum of top-10 weights.
            uw_etf_top1_weight: Largest holding weight (concentration).
            uw_etf_avg_call_put_skew: Mean (call-put)/(call+put) premium across
                holdings — positive = bullish options bias inside the basket.
            uw_etf_bullish_share: Share of holdings with bullish > bearish premium.
            uw_etf_options_coverage: Share of holdings with has_options=true.
        """
        keys = [
            "uw_etf_holdings_count",
            "uw_etf_top10_weight",
            "uw_etf_top1_weight",
            "uw_etf_avg_call_put_skew",
            "uw_etf_bullish_share",
            "uw_etf_options_coverage",
        ]
        out: dict[str, float] = {k: NAN for k in keys}
        if not holdings:
            return out

        out["uw_etf_holdings_count"] = float(len(holdings))

        weights = sorted(
            [h["weight"] for h in holdings if not math.isnan(h["weight"])],
            reverse=True,
        )
        if weights:
            out["uw_etf_top1_weight"] = weights[0]
            out["uw_etf_top10_weight"] = sum(weights[:10])

        skews: list[float] = []
        bullish = 0
        compared = 0
        with_options = 0
        for h in holdings:
            cp, pp = h["call_premium"], h["put_premium"]
            if not math.isnan(cp) and not math.isnan(pp) and (cp + pp) > 0:
                skews.append((cp - pp) / (cp + pp))
                with_options += 1

            bp, brp = h["bullish_premium"], h["bearish_premium"]
            if not math.isnan(bp) and not math.isnan(brp):
                compared += 1
                if bp > brp:
                    bullish += 1

        if skews:
            out["uw_etf_avg_call_put_skew"] = sum(skews) / len(skews)
            out["uw_etf_options_coverage"] = with_options / len(holdings)
        if compared:
            out["uw_etf_bullish_share"] = bullish / compared

        return out

    @staticmethod
    def aggregate_passive_exposure(
        per_etf_holdings: dict[str, list[dict]],
        ticker: str,
    ) -> dict[str, float]:
        """Reverse view: total passive-ETF exposure to a single name.

        Sums weights for `ticker` across all ETFs we have holdings for.
        Useful to compute uw_etf_passive_weight / uw_etf_passive_etf_count
        per equity name.
        """
        ticker = ticker.upper()
        weights: list[float] = []
        for _etf, holdings in per_etf_holdings.items():
            for h in holdings:
                if h.get("ticker") == ticker and not math.isnan(h.get("weight", NAN)):
                    weights.append(h["weight"])
                    break  # one weight per ETF max
        if not weights:
            return {"uw_etf_passive_weight": NAN, "uw_etf_passive_etf_count": 0.0}
        return {
            "uw_etf_passive_weight": sum(weights),
            "uw_etf_passive_etf_count": float(len(weights)),
        }


def _safe_float(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN

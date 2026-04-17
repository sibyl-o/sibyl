"""Fetch market-wide data from Unusual Whales — P2 endpoints.

Consolidates: sector tide, market OI change, total options volume,
top net impact, FDA calendar, market insider buy/sells, sector insider flow,
earnings, news headlines, ETF inflows.

These are cross-sectional/market-level signals, not per-ticker.
"""

from __future__ import annotations

import logging
import math

logger = logging.getLogger(__name__)
NAN = float("nan")


class UWMarketWideFetcher:
    """Fetch all market-wide signals from UW in one pass."""

    def __init__(self, client=None):
        self._client = client

    def _ensure_client(self):
        if self._client is None:
            from sibyl.domains.equities.data.uw_client import UnusualWhalesClient

            self._client = UnusualWhalesClient()
        return self._client

    async def fetch_all(self) -> dict:
        """Fetch all market-wide endpoints. Returns dict of raw data."""
        client = self._ensure_client()
        results = {}

        endpoints = [
            ("oi_change", "/market/oi-change"),
            ("total_options_volume", "/market/total-options-volume"),
            ("top_net_impact", "/market/top-net-impact"),
            ("insider_buy_sells", "/market/insider-buy-sells"),
            ("fda_calendar", "/market/fda-calendar"),
            ("economic_calendar", "/market/economic-calendar"),
        ]

        for key, path in endpoints:
            data = await client.get(path)
            results[key] = data.get("data", []) if data else []

        return results

    async def fetch_sector_tide(self, sector: str) -> list[dict]:
        """Fetch per-sector options sentiment."""
        client = self._ensure_client()
        data = await client.get(f"/market/{sector}/sector-tide")
        return data.get("data", []) if data else []

    async def fetch_etf_flow(self, etf: str) -> list[dict]:
        """Fetch ETF inflow/outflow."""
        client = self._ensure_client()
        data = await client.get(f"/etfs/{etf}/in-outflow")
        return data.get("data", []) if data else []

    async def fetch_sector_insider_flow(self, sector: str) -> list[dict]:
        """Fetch insider flow by sector."""
        client = self._ensure_client()
        data = await client.get(f"/insider/{sector}/sector-flow")
        return data.get("data", []) if data else []

    async def fetch_institution_activity(self, name: str) -> list[dict]:
        """Fetch institutional trading activity."""
        client = self._ensure_client()
        data = await client.get(f"/institution/{name}/activity/v2")
        return data.get("data", []) if data else []

    async def fetch_earnings(self, ticker: str) -> list[dict]:
        """Fetch historical earnings for a ticker."""
        client = self._ensure_client()
        data = await client.get(f"/earnings/{ticker.upper()}")
        return data.get("data", []) if data else []

    async def fetch_news(self, ticker: str = "") -> list[dict]:
        """Fetch financial news headlines."""
        client = self._ensure_client()
        params = {}
        if ticker:
            params["ticker_symbol"] = ticker.upper()
        data = await client.get("/news/headlines", params=params)
        return data.get("data", []) if data else []

    async def fetch_short_screener(self) -> list[dict]:
        """Fetch market-wide short squeeze candidates."""
        client = self._ensure_client()
        data = await client.get("/short_screener")
        return data.get("data", []) if data else []

    async def fetch_option_screener(self, **filters) -> list[dict]:
        """Fetch hottest options chains with filters."""
        client = self._ensure_client()
        data = await client.get("/screener/option-contracts", params=filters)
        return data.get("data", []) if data else []

    @staticmethod
    def compute_market_signals(data: dict) -> dict[str, float]:
        """Compute ~15 market-wide features from aggregated data."""
        out: dict[str, float] = {}

        # Market OI breadth
        oi_data = data.get("oi_change", [])
        if oi_data and isinstance(oi_data, list):
            out["uw_market_oi_breadth"] = float(len(oi_data))
        else:
            out["uw_market_oi_breadth"] = NAN

        # Total options volume
        vol_data = data.get("total_options_volume", [])
        if vol_data and isinstance(vol_data, list):
            latest = vol_data[0] if vol_data else {}
            call_vol = _sf(latest.get("call_volume", latest.get("total_call_volume")))
            put_vol = _sf(latest.get("put_volume", latest.get("total_put_volume")))
            if _v(call_vol) and _v(put_vol) and call_vol > 0:
                out["uw_market_pc_ratio"] = put_vol / call_vol
                out["uw_market_total_volume"] = call_vol + put_vol
            else:
                out["uw_market_pc_ratio"] = NAN
                out["uw_market_total_volume"] = NAN
        else:
            out["uw_market_pc_ratio"] = NAN
            out["uw_market_total_volume"] = NAN

        # Top net impact (smart money direction)
        impact = data.get("top_net_impact", [])
        if impact and isinstance(impact, list):
            bullish = sum(1 for r in impact if _sf(r.get("net_premium", 0)) > 0)
            bearish = sum(1 for r in impact if _sf(r.get("net_premium", 0)) < 0)
            total = bullish + bearish
            out["uw_smart_money_ratio"] = bullish / total if total > 0 else NAN
        else:
            out["uw_smart_money_ratio"] = NAN

        # Market insider sentiment
        insider = data.get("insider_buy_sells", [])
        if insider and isinstance(insider, list):
            buys = sum(1 for r in insider if r.get("transaction_type") in ("buy", "Buy", "P"))
            sells = sum(1 for r in insider if r.get("transaction_type") in ("sell", "Sell", "S"))
            total = buys + sells
            out["uw_market_insider_ratio"] = buys / total if total > 0 else NAN
            out["uw_market_insider_breadth"] = float(total)
        else:
            out["uw_market_insider_ratio"] = NAN
            out["uw_market_insider_breadth"] = NAN

        # FDA catalyst count
        fda = data.get("fda_calendar", [])
        out["uw_fda_catalyst_count"] = float(len(fda)) if fda else 0.0

        return out

    @staticmethod
    def compute_earnings_signals(records: list[dict]) -> dict[str, float]:
        """3 features from historical earnings reactions."""
        out = {
            "uw_avg_earnings_reaction": NAN,
            "uw_earnings_beat_rate": NAN,
            "uw_expected_move_accuracy": NAN,
        }
        if not records:
            return out

        reactions = []
        beats = 0
        total = 0
        for r in records:
            actual = _sf(r.get("actual_eps", r.get("eps")))
            estimated = _sf(r.get("estimated_eps", r.get("consensus")))
            reaction = _sf(r.get("price_reaction_pct", r.get("next_day_return")))

            if _v(actual) and _v(estimated):
                total += 1
                if actual > estimated:
                    beats += 1
            if _v(reaction):
                reactions.append(reaction)

        if reactions:
            out["uw_avg_earnings_reaction"] = sum(reactions) / len(reactions)
        if total > 0:
            out["uw_earnings_beat_rate"] = beats / total

        return out


def _sf(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _v(val: float) -> bool:
    return not math.isnan(val)

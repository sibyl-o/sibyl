"""Fetch financial growth metrics from FMP API.

Requires ``FMP_API_KEY`` env var (Premium tier).

Usage:
    fetcher = GrowthFetcher()
    growth = await fetcher.fetch_financial_growth("AAPL", period="quarter", limit=8)
    signals = GrowthFetcher.compute_growth_signals(growth)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class GrowthFetcher:
    """Fetch financial growth metrics from FMP."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FMP_API_KEY is required. Get a key at https://financialmodelingprep.com"
            )
        return self._api_key

    async def fetch_financial_growth(
        self,
        ticker: str,
        period: str = "quarter",
        limit: int = 8,
    ) -> list[dict]:
        """Fetch quarterly/annual financial growth from /financial-growth.

        Args:
            ticker: Stock ticker symbol.
            period: ``"quarter"`` or ``"annual"``.
            limit: Number of periods to fetch.

        Returns:
            List of dicts with keys: date, revenue_growth, eps_growth,
            net_income_growth, gross_profit_growth, operating_income_growth,
            fcf_growth, rd_expense_growth, sga_growth.
            Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/financial-growth",
                params={
                    "symbol": ticker,
                    "period": period,
                    "limit": str(limit),
                    "apikey": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP financial growth fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            results.append(
                {
                    "date": entry.get("date", ""),
                    "revenue_growth": entry.get("revenueGrowth"),
                    "eps_growth": entry.get("epsgrowth"),
                    "net_income_growth": entry.get("netIncomeGrowth"),
                    "gross_profit_growth": entry.get("grossProfitGrowth"),
                    "operating_income_growth": entry.get("operatingIncomeGrowth"),
                    "fcf_growth": entry.get("freeCashFlowGrowth"),
                    "rd_expense_growth": entry.get("rdExpenseGrowth"),
                    "sga_growth": entry.get("sgaExpenseGrowth"),
                }
            )

        logger.info("Fetched %d financial growth records for %s", len(results), ticker)
        return results

    @staticmethod
    def compute_growth_signals(growth_data: list[dict]) -> dict:
        """Compute feature-ready growth signals.

        Uses up to 12 quarters for 3-year compounded growth. Growth rates
        are compounded as ``(1+g1)*(1+g2)*...*(1+gN) - 1`` where each
        ``gi`` is a decimal growth rate.

        Args:
            growth_data: List of growth dicts from
                :meth:`fetch_financial_growth`, most recent first.

        Returns:
            Dict with keys:
                revenue_growth_3y: Compounded 3-year revenue growth.
                eps_growth_3y: Compounded 3-year EPS growth.
                fcf_growth_3y: Compounded 3-year FCF growth.
                margin_expansion_rate: Average change in operating income
                    growth minus revenue growth (positive = expanding margins).
                growth_stability: ``1 - (std / mean)`` of quarterly revenue
                    growth rates. Higher = more stable.
                growth_acceleration: Most recent quarter revenue growth
                    minus the average of all quarters.
        """
        defaults = {
            "revenue_growth_3y": 0.0,
            "eps_growth_3y": 0.0,
            "fcf_growth_3y": 0.0,
            "margin_expansion_rate": 0.0,
            "growth_stability": 0.0,
            "growth_acceleration": 0.0,
        }

        if not growth_data:
            return defaults

        def _compound(field: str, data: list[dict], max_periods: int = 12) -> float:
            """Compound growth rates over *max_periods* quarters."""
            product = 1.0
            count = 0
            for entry in data[:max_periods]:
                g = entry.get(field)
                if g is None:
                    continue
                try:
                    product *= 1.0 + float(g)
                    count += 1
                except (TypeError, ValueError):
                    continue
            if count == 0:
                return 0.0
            return product - 1.0

        revenue_growth_3y = _compound("revenue_growth", growth_data, 12)
        eps_growth_3y = _compound("eps_growth", growth_data, 12)
        fcf_growth_3y = _compound("fcf_growth", growth_data, 12)

        # Margin expansion: avg(operating_income_growth - revenue_growth)
        margin_diffs: list[float] = []
        for entry in growth_data:
            oi = entry.get("operating_income_growth")
            rv = entry.get("revenue_growth")
            if oi is not None and rv is not None:
                try:
                    margin_diffs.append(float(oi) - float(rv))
                except (TypeError, ValueError):
                    continue
        margin_expansion_rate = sum(margin_diffs) / len(margin_diffs) if margin_diffs else 0.0

        # Growth stability: 1 - (std / mean) of revenue growth rates
        rev_rates: list[float] = []
        for entry in growth_data:
            g = entry.get("revenue_growth")
            if g is not None:
                try:
                    rev_rates.append(float(g))
                except (TypeError, ValueError):
                    continue

        growth_stability = 0.0
        if len(rev_rates) >= 2:
            mean_r = sum(rev_rates) / len(rev_rates)
            if mean_r != 0.0:
                variance = sum((r - mean_r) ** 2 for r in rev_rates) / len(rev_rates)
                std_r = variance**0.5
                growth_stability = 1.0 - (std_r / abs(mean_r))

        # Growth acceleration: most recent quarter minus average
        growth_acceleration = 0.0
        if rev_rates:
            mean_all = sum(rev_rates) / len(rev_rates)
            growth_acceleration = rev_rates[0] - mean_all

        return {
            "revenue_growth_3y": revenue_growth_3y,
            "eps_growth_3y": eps_growth_3y,
            "fcf_growth_3y": fcf_growth_3y,
            "margin_expansion_rate": margin_expansion_rate,
            "growth_stability": growth_stability,
            "growth_acceleration": growth_acceleration,
        }

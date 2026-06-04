"""Fetch fundamental data from Financial Modeling Prep (FMP) API.

Requires ``FMP_API_KEY`` env var.
https://site.financialmodelingprep.com/developer/docs

Usage:
    fetcher = FundamentalFetcher()
    ratios = await fetcher.fetch_ratios("AAPL")
    profile = await fetcher.fetch_profile("AAPL")
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class FundamentalFetcher:
    """Fetch fundamental data from FMP."""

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

    async def _get(self, endpoint: str, params: dict | None = None) -> list | dict:
        """Execute a GET request against FMP, returning parsed JSON."""
        key = self._require_key()
        all_params = {"apikey": key}
        if params:
            all_params.update(params)

        try:
            resp = await self._client.get(endpoint, params=all_params)
            resp.raise_for_status()
            result: list | dict = resp.json()
            return result
        except httpx.HTTPStatusError as exc:
            # Log status only — the exception's str() embeds the full request URL,
            # which carries ?apikey=<secret>. Never log the raw exc here.
            logger.warning("FMP fetch failed for %s: HTTP %s", endpoint, exc.response.status_code)
            return []
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP fetch failed for %s: %s", endpoint, type(exc).__name__)
            return []

    async def fetch_income_statement(
        self,
        ticker: str,
        period: str = "annual",
        limit: int = 5,
    ) -> list[dict]:
        """Fetch income statement data.

        Args:
            ticker: Stock ticker symbol.
            period: "annual" or "quarter".
            limit: Number of periods to fetch.

        Returns:
            List of income statement dicts (most recent first).
        """
        ticker = ticker.upper()
        result = await self._get(
            "/income-statement",
            {"symbol": ticker, "period": period, "limit": str(limit)},
        )
        if isinstance(result, list):
            logger.info("Fetched %d income statements for %s", len(result), ticker)
            return result
        return []

    async def fetch_balance_sheet(
        self,
        ticker: str,
        period: str = "annual",
        limit: int = 5,
    ) -> list[dict]:
        """Fetch balance sheet data.

        Args:
            ticker: Stock ticker symbol.
            period: "annual" or "quarter".
            limit: Number of periods to fetch.

        Returns:
            List of balance sheet dicts (most recent first).
        """
        ticker = ticker.upper()
        result = await self._get(
            "/balance-sheet-statement",
            {"symbol": ticker, "period": period, "limit": str(limit)},
        )
        if isinstance(result, list):
            logger.info("Fetched %d balance sheets for %s", len(result), ticker)
            return result
        return []

    async def fetch_ratios(
        self,
        ticker: str,
        period: str = "annual",
        limit: int = 5,
    ) -> list[dict]:
        """Fetch financial ratios (PE, PB, ROE, etc.).

        Args:
            ticker: Stock ticker symbol.
            period: "annual" or "quarter".
            limit: Number of periods to fetch.

        Returns:
            List of ratio dicts with keys like peRatioTTM, pbRatio, etc.
        """
        ticker = ticker.upper()
        result = await self._get(
            "/ratios",
            {"symbol": ticker, "period": period, "limit": str(limit)},
        )
        if isinstance(result, list):
            logger.info("Fetched %d ratio periods for %s", len(result), ticker)
            return result
        return []

    async def fetch_key_metrics(
        self,
        ticker: str,
        period: str = "annual",
        limit: int = 5,
    ) -> list[dict]:
        """Fetch key metrics (EV/EBITDA, revenue per share, etc.).

        Args:
            ticker: Stock ticker symbol.
            period: "annual" or "quarter".
            limit: Number of periods to fetch.

        Returns:
            List of key metrics dicts.
        """
        ticker = ticker.upper()
        result = await self._get(
            "/key-metrics",
            {"symbol": ticker, "period": period, "limit": str(limit)},
        )
        if isinstance(result, list):
            logger.info("Fetched %d key metrics periods for %s", len(result), ticker)
            return result
        return []

    async def fetch_earnings_estimates(self, ticker: str) -> list[dict]:
        """Fetch analyst earnings estimates (annual — quarterly is premium-gated).

        Returns:
            List of estimate dicts with keys: date, estimatedRevenueLow,
            estimatedRevenueHigh, estimatedRevenueAvg, estimatedEpsAvg, etc.
        """
        ticker = ticker.upper()
        result = await self._get(
            "/analyst-estimates",
            {"symbol": ticker, "period": "annual"},
        )
        if isinstance(result, list):
            logger.info("Fetched %d earnings estimates for %s", len(result), ticker)
            return result
        return []

    async def fetch_financial_growth(
        self,
        ticker: str,
        period: str = "quarter",
        limit: int = 8,
    ) -> list[dict]:
        """Fetch financial growth metrics (revenue growth, EPS growth, etc.).

        Args:
            ticker: Stock ticker symbol.
            period: "annual" or "quarter".
            limit: Number of periods to fetch.

        Returns:
            List of growth dicts with keys like revenueGrowth, epsgrowth, etc.
        """
        ticker = ticker.upper()
        result = await self._get(
            "/financial-growth",
            {"symbol": ticker, "period": period, "limit": str(limit)},
        )
        if isinstance(result, list):
            logger.info("Fetched %d financial growth periods for %s", len(result), ticker)
            return result
        return []

    async def fetch_financial_score(self, ticker: str) -> dict:
        """Fetch financial scores (Altman Z, Piotroski F).

        Uses FMP ``/stable/financial-scores`` (verified available on the current
        key, 2026-06-04). The legacy ``/score`` path 404s on the /stable API —
        that wrong endpoint silently returned {} for every ticker, leaving the
        equities Piotroski/Altman quality gate with zero data (a no-op).
        ``interestCoverage`` is not in the /financial-scores payload; it's
        skipped gracefully when absent.

        Returns:
            Dict with keys: altmanZScore, piotroskiScore (+ interestCoverage if
            present). Empty dict if not found.
        """
        ticker = ticker.upper()
        raw = await self._get("/financial-scores", {"symbol": ticker})
        if isinstance(raw, list) and raw:
            latest = raw[0]
            result: dict = {}
            for key in ("altmanZScore", "piotroskiScore", "interestCoverage"):
                val = latest.get(key)
                if val is not None:
                    result[key] = float(val)
            logger.info("Fetched financial scores for %s: %s", ticker, list(result.keys()))
            return result
        return {}

    async def fetch_profile(self, ticker: str) -> dict:
        """Fetch company profile (sector, market cap, description, etc.).

        Returns:
            Profile dict with keys: symbol, companyName, sector, industry,
            mktCap, price, beta, volAvg, description, etc.
            Empty dict if not found.
        """
        ticker = ticker.upper()
        raw = await self._get("/profile", {"symbol": ticker})
        if isinstance(raw, list) and raw:
            logger.info("Fetched profile for %s", ticker)
            profile: dict = raw[0]
            return profile
        return {}

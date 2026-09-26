"""Fetch macro indicators from the FRED (Federal Reserve Economic Data) API.

Requires a free API key (env var ``FRED_API_KEY``).
https://fred.stlouisfed.org/docs/api/api_key.html

Series tracked:
    VIXCLS       — CBOE VIX (risk sentiment)
    DTWEXBGS     — Trade-Weighted USD Index (DXY proxy)
    DGS10        — 10-Year Treasury Yield
    DGS2         — 2-Year Treasury Yield
    DFF          — Fed Funds Rate
    T10Y2Y       — 10Y-2Y Treasury Spread (yield curve inversion indicator)
    WALCL        — Fed Balance Sheet Total Assets (liquidity proxy)
    M2SL         — M2 Money Supply
    BAMLH0A0HYM2 — ICE BofA High Yield Spread (risk appetite)

    Macro releases (added 2026-05 for paper-economics settler):
    CPIAUCSL     — CPI All-Urban (settles KXCPI MoM contracts)
    PAYEMS       — Total nonfarm payrolls (settles KXPAYROLLS contracts)
    GDPC1        — Real GDP, quarterly (settles KXGDP contracts)
    UNRATE       — Unemployment rate (KXUNEMPLOYMENT contracts)
    PCE          — Personal Consumption Expenditures
    ICSA         — Initial jobless claims, weekly
    CCSA         — Continued jobless claims, weekly
    MANEMP       — Manufacturing employment
    IPMAN        — Industrial production: manufacturing
    T10YIE       — 10Y breakeven inflation
    T5YIFR       — 5Y/5Y forward inflation expectation

Usage:
    fetcher = MacroFetcher()
    points = await fetcher.fetch_series("VIXCLS", start, end)
    all_data = await fetcher.fetch_all(start, end)
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from sibyl.domains.crypto.data.rate_limiter import RateLimiter
from sibyl.domains.crypto.data.schema import MacroPoint
from sibyl.domains.crypto.data.validation import FREDObservation, validate_rows

logger = logging.getLogger(__name__)

FRED_BASE = "https://api.stlouisfed.org"

MACRO_SERIES = [
    # Original 9 (used by crypto features)
    "VIXCLS",
    "DTWEXBGS",
    "DGS10",
    "DGS2",
    "DFF",
    "T10Y2Y",
    "WALCL",
    "M2SL",
    "BAMLH0A0HYM2",
    # Macro releases (added 2026-05 for paper-economics settler).
    # Without these, the FRED parquet store stops at 2026-01 even though
    # the daily ingest runs successfully — so the economics settler's
    # freshness guard skips every settleable position.
    "CPIAUCSL",
    "PAYEMS",
    "GDPC1",
    "UNRATE",
    "PCE",
    "ICSA",
    "CCSA",
    "MANEMP",
    "IPMAN",
    "T10YIE",
    "T5YIFR",
    # Commodity coverage (audit 2026-05-21 EC1). Brent crude + gold +
    # ag grains for any future commodity-prefix Kalshi contracts.
    # WTI (DCOILWTICO) was already in ECONOMICS_FRED_SERIES.
    "DCOILBRENTEU",  # Brent crude oil ($/barrel, daily)
    "GOLDAMGBD228NLBM",  # London Bullion Market gold AM fix ($/oz, daily)
    "WPU0121",  # Producer price index — corn (monthly)
    "WPU0122",  # Producer price index — wheat (monthly)
]


def scrub_secret(text: str, secret: str) -> str:
    """``text`` with every occurrence of ``secret``, raw or percent-encoded, redacted.

    FRED authenticates by QUERY PARAMETER, so the key is inside every request URL, and
    httpx embeds that URL in ``HTTPStatusError`` / ``RequestError`` messages. Anything
    derived from such an exception passes through here before it is logged.
    """
    if not secret:
        return text
    for form in {secret, quote(secret, safe="")}:
        text = text.replace(form, "<redacted>")
    return text


class MacroFetcher:
    """Fetch macro indicators from FRED."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FRED_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=FRED_BASE, timeout=timeout)
        self._limiter = RateLimiter(requests_per_second=10, burst=5)

    async def close(self) -> None:
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FRED_API_KEY is required. Get a free key at "
                "https://fred.stlouisfed.org/docs/api/api_key.html"
            )
        return self._api_key

    async def fetch_series(
        self,
        series_id: str,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> list[MacroPoint]:
        """Fetch a single FRED series.

        Returns a list of (timestamp, value) sorted by time ascending.
        Missing values (marked as '.' by FRED) are skipped.
        """
        key = self._require_key()

        params: dict[str, str] = {
            "series_id": series_id,
            "api_key": key,
            "file_type": "json",
        }
        if start:
            params["observation_start"] = start.strftime("%Y-%m-%d")
        if end:
            params["observation_end"] = end.strftime("%Y-%m-%d")

        try:
            await self._limiter.acquire()
            resp = await self._client.get(
                "/fred/series/observations",
                params=params,
            )
            if await self._limiter.handle_response(resp):
                # Retry once after 429 backoff
                await self._limiter.acquire()
                resp = await self._client.get(
                    "/fred/series/observations",
                    params=params,
                )
            resp.raise_for_status()
            observations = resp.json().get("observations", [])
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            # The message carries the request URL, and the URL carries the key.
            logger.warning(
                "FRED fetch failed for %s: %s: %s",
                series_id,
                type(exc).__name__,
                scrub_secret(str(exc), key),
            )
            return []

        validated, stats = validate_rows(
            observations,
            FREDObservation,
            source=f"fred_{series_id}",
        )
        self._last_validation_stats = stats

        points: list[MacroPoint] = []
        for obs in validated:
            if obs.is_missing:
                continue  # FRED uses '.' for missing data
            try:
                ts = datetime.strptime(obs.date, "%Y-%m-%d").replace(tzinfo=UTC)
                points.append(MacroPoint(timestamp=ts, value=float(obs.value)))
            except (ValueError, KeyError):
                continue

        points.sort(key=lambda p: p.timestamp)
        logger.info(
            "FRED: fetched %d observations for %s [validated: %d/%d, invalid: %d]",
            len(points),
            series_id,
            stats.valid_rows,
            stats.total_rows,
            stats.invalid_rows,
        )
        return points

    async def fetch_all(
        self,
        start: datetime | None = None,
        end: datetime | None = None,
    ) -> dict[str, list[MacroPoint]]:
        """Fetch all tracked macro series.

        Returns dict of series_id → list of MacroPoint.
        """
        result: dict[str, list[MacroPoint]] = {}
        for series_id in MACRO_SERIES:
            result[series_id] = await self.fetch_series(series_id, start, end)
        return result

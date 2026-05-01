"""BLS employment data fetcher — Pillar 4 Wedge 4A (alpha-discovery push).

The Bureau of Labor Statistics publishes labor-market series at a much
finer granularity than what FRED redistributes:

* **JOLTS** — Job Openings and Labor Turnover Survey: openings, hires,
  total separations, quits, layoffs, by industry and region.
* **CES** — Current Employment Statistics: employment, hours, earnings
  by NAICS sector.
* **CPS** — Current Population Survey: unemployment by demographic
  (age × race × education).

FRED already exposes UNRATE + ICSA via :class:`MacroDataProvider`
(see ``src/sibyl/domains/shared/macro_provider.py:66``). This fetcher
deliberately does **not** duplicate those — it pulls the disaggregated
BLS series that FRED doesn't redistribute (e.g. JOLTS quit rate by
sector, manufacturing/services employment splits, demographic
unemployment).

Free public BLS API: ``https://api.bls.gov/publicAPI/v2/timeseries/data/``.
No auth required for ≤25 queries/day per IP. An optional API key
(env ``BLS_API_KEY``) lifts the quota to 500 queries/day. The fetcher
gracefully falls back to anonymous mode if the key is unset.

The series-id catalog is intentionally short (~12 series) so the daily
fetcher fits comfortably under the anonymous quota even with retries
and operator manual runs.

Usage::

    fetcher = BLSEmploymentFetcher()
    df = await fetcher.fetch()  # all default series, latest 24 months
    fetcher.aclose_sync()  # or `await fetcher.close()`
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

BLS_API_BASE = "https://api.bls.gov/publicAPI/v2"

# BLS series catalog — picked for finest disaggregation that FRED
# doesn't redistribute. All are monthly. Series IDs follow BLS naming
# (8 chars surveys + suffix). Documentation:
# https://www.bls.gov/help/hlpforma.htm
_DEFAULT_SERIES: dict[str, str] = {
    # JOLTS — total private sector
    "JTU0000000000000000JOL": "jolts_openings_total",
    "JTU0000000000000000HIL": "jolts_hires_total",
    "JTU0000000000000000QUL": "jolts_quits_total",
    "JTU0000000000000000LDL": "jolts_layoffs_total",
    "JTU0000000000000000TSL": "jolts_separations_total",
    # JOLTS — manufacturing (sector 30): leading indicator for
    # earnings-season equity macro factor.
    "JTU3000000000000000JOL": "jolts_openings_manufacturing",
    "JTU3000000000000000QUL": "jolts_quits_manufacturing",
    # CES — sector employment level (thousands, seasonally adjusted)
    "CES0000000001": "ces_total_nonfarm",
    "CES3000000001": "ces_manufacturing",
    "CES4000000001": "ces_trade_transport_utilities",
    "CES6000000001": "ces_professional_business_services",
    # CPS — demographic unemployment (age 25-54, prime working-age)
    "LNS14000060": "unrate_prime_age",
}


class BLSEmploymentFetcher:
    """Async BLS Public Data API client for labor-market series.

    Args:
        api_key: BLS API key. Reads ``BLS_API_KEY`` env if blank.
            Optional — anonymous mode caps at 25 queries/day/IP.
        timeout: HTTP request timeout in seconds. Default 30.
    """

    def __init__(self, api_key: str = "", *, timeout: float = 30.0) -> None:
        self._api_key = api_key or os.environ.get("BLS_API_KEY", "")
        self._client = httpx.AsyncClient(timeout=timeout)

    async def close(self) -> None:
        await self._client.aclose()

    def aclose_sync(self) -> None:
        """Close synchronously — convenience for non-async callers."""
        try:
            import asyncio

            asyncio.run(self.close())
        except RuntimeError:
            # Already in an event loop; caller should `await close()` instead.
            pass

    async def fetch(
        self,
        *,
        series: dict[str, str] | None = None,
        start_year: int | None = None,
        end_year: int | None = None,
    ) -> pd.DataFrame:
        """Fetch one DataFrame containing every requested series.

        Args:
            series: Mapping of BLS series id → friendly column name. When
                ``None``, uses :data:`_DEFAULT_SERIES`.
            start_year: First year to fetch. Defaults to two years back.
            end_year: Last year. Defaults to current year.

        Returns:
            Long-format DataFrame with columns ``date, series_id,
            series_name, value, period``. Empty on API error or empty
            payload (best-effort — never raises).
        """
        catalog = series or _DEFAULT_SERIES
        now = datetime.now(UTC)
        end = end_year or now.year
        start = start_year or (end - 2)

        rows = await self._post_series(list(catalog.keys()), start, end)
        if not rows:
            return pd.DataFrame(columns=["date", "series_id", "series_name", "value", "period"])

        out: list[dict[str, Any]] = []
        for series_id, monthly in rows.items():
            name = catalog.get(series_id, series_id)
            for entry in monthly:
                date = _parse_bls_date(entry.get("year"), entry.get("period"))
                if date is None:
                    continue
                value = _as_float(entry.get("value"))
                if value is None:
                    continue
                out.append(
                    {
                        "date": date,
                        "series_id": series_id,
                        "series_name": name,
                        "value": value,
                        "period": entry.get("period"),
                    }
                )

        df = pd.DataFrame(out)
        if df.empty:
            return df
        df["date"] = pd.to_datetime(df["date"], utc=True)
        return df.sort_values(["series_id", "date"]).reset_index(drop=True)

    async def _post_series(
        self,
        series_ids: list[str],
        start_year: int,
        end_year: int,
    ) -> dict[str, list[dict[str, Any]]]:
        """POST the series-batch request and parse the response.

        Returns ``{series_id: [{year, period, value}, ...]}``. Empty on
        any HTTP/parse error — the caller should treat empty as "no
        data this run, try again tomorrow."
        """
        payload: dict[str, Any] = {
            "seriesid": series_ids,
            "startyear": str(start_year),
            "endyear": str(end_year),
        }
        if self._api_key:
            payload["registrationkey"] = self._api_key

        try:
            resp = await self._client.post(
                f"{BLS_API_BASE}/timeseries/data/",
                json=payload,
                headers={"Content-Type": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("BLS API call failed: %s", exc)
            return {}

        # BLS responds with status="REQUEST_SUCCEEDED" when OK; otherwise
        # the message field carries the error reason (most common: quota
        # exceeded). Soft-fail in either case — operator can retry.
        status = data.get("status")
        if status != "REQUEST_SUCCEEDED":
            messages = data.get("message", [])
            logger.warning("BLS API status=%s, messages=%s", status, messages)
            return {}

        result: dict[str, list[dict[str, Any]]] = {}
        for series_record in data.get("Results", {}).get("series", []):
            sid = series_record.get("seriesID", "")
            if not sid:
                continue
            result[sid] = list(series_record.get("data", []))
        return result


def _parse_bls_date(year: Any, period: Any) -> datetime | None:
    """Convert ``(year='2026', period='M03')`` → ``date(2026, 3, 1)``.

    Period encoding: ``M01..M12`` for months, ``Q01..Q04`` for quarters,
    ``A01`` for annual. We only handle the monthly form here — the
    catalog above is intentionally monthly-only.
    """
    if year is None or period is None:
        return None
    try:
        y = int(year)
        p = str(period)
    except (TypeError, ValueError):
        return None
    if not p.startswith("M") or len(p) != 3:
        return None
    try:
        m = int(p[1:])
    except ValueError:
        return None
    if not 1 <= m <= 12:
        return None
    try:
        return datetime(y, m, 1, tzinfo=UTC)
    except ValueError:
        return None


def _as_float(v: Any) -> float | None:
    """BLS returns values as strings; some are dot-prefixed (preliminary)."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

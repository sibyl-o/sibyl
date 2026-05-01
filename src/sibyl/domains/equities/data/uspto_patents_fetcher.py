"""USPTO patents fetcher — Pillar 4 Wedge 4C (alpha-discovery push).

Patent grants are a leading indicator for innovation-intensive
equities (semiconductors, biotech, software). The grant velocity
(patents per quarter) and citation depth correlate with future R&D
productivity 2-3 years out.

Source: USPTO PatentsView API (free, no auth required).
Documentation: https://search.patentsview.org/docs/

PatentsView is the canonical free data source. The API supports SQL-
like POST queries against the bulk patent database. Anonymous mode is
generous (~45 requests/minute) so even a daily run across our top ~50
S&P 500 tickers fits comfortably.

The fetcher is intentionally narrow: per-ticker quarterly aggregates
of (grants, mean citations received, median grant-to-publication days)
yields ~6 features after Wedge 4D's trend/anomaly rollup. The vessel-
level "patent-by-patent claim text" route would unlock another 30+
features but adds NLP overhead the v1 doesn't need.

Usage::

    fetcher = USPTOPatentsFetcher()
    df = await fetcher.fetch(assignees=["APPLE INC", "MICROSOFT CORPORATION"])
    await fetcher.close()
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

PATENTSVIEW_BASE = "https://search.patentsview.org/api/v1"

# Default tickers→assignee-name mapping. PatentsView's assignee field is
# free-text; we ship a small canonical mapping for the heaviest patenters
# in the v8c equity universe. Operators can extend this without code
# changes by passing custom ``assignees`` to fetch().
DEFAULT_ASSIGNEES: tuple[tuple[str, str], ...] = (
    ("AAPL", "APPLE INC"),
    ("MSFT", "MICROSOFT CORPORATION"),
    ("GOOGL", "GOOGLE LLC"),
    ("META", "META PLATFORMS, INC."),
    ("AMZN", "AMAZON TECHNOLOGIES, INC."),
    ("INTC", "INTEL CORPORATION"),
    ("NVDA", "NVIDIA CORPORATION"),
    ("AMD", "ADVANCED MICRO DEVICES, INC."),
    ("TSLA", "TESLA, INC."),
    ("IBM", "INTERNATIONAL BUSINESS MACHINES CORPORATION"),
)


class USPTOPatentsFetcher:
    """Async fetcher for USPTO PatentsView patent grants.

    Args:
        timeout: HTTP timeout in seconds. Default 60 (PatentsView can
            be slow on complex queries even with low result limits).
        lookback_days: How many days back to fetch grants. Default 90.
            Quarterly window matches the natural grant cadence.
    """

    def __init__(
        self,
        *,
        timeout: float = 60.0,
        lookback_days: int = 90,
    ) -> None:
        self._client = httpx.AsyncClient(timeout=timeout)
        self._lookback_days = lookback_days

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        *,
        assignees: tuple[tuple[str, str], ...] | None = None,
    ) -> pd.DataFrame:
        """Fetch patent grants for each (ticker, assignee_name).

        Returns long-format DataFrame:
        ``date, ticker, n_grants, mean_citations, median_grant_age_days``.
        Empty DataFrame on total failure (same soft-fail contract as the
        other altdata fetchers).
        """
        targets = assignees or DEFAULT_ASSIGNEES
        end = datetime.now(UTC)
        start = end - timedelta(days=self._lookback_days)

        rows: list[dict[str, Any]] = []
        for ticker, assignee_name in targets:
            grants = await self._fetch_grants(assignee_name, start, end)
            if grants is None:
                logger.warning("USPTO: no data for %s/%s", ticker, assignee_name)
                continue
            agg = _aggregate_grants(grants)
            rows.append(
                {
                    "date": end,
                    "ticker": ticker,
                    "assignee": assignee_name,
                    "n_grants": agg["n_grants"],
                    "mean_citations": agg["mean_citations"],
                    "median_grant_age_days": agg["median_grant_age_days"],
                    "lookback_days": self._lookback_days,
                }
            )

        if not rows:
            return pd.DataFrame(
                columns=[
                    "date",
                    "ticker",
                    "assignee",
                    "n_grants",
                    "mean_citations",
                    "median_grant_age_days",
                    "lookback_days",
                ]
            )
        df = pd.DataFrame(rows)
        df["date"] = pd.to_datetime(df["date"], utc=True)
        return df.sort_values("ticker").reset_index(drop=True)

    async def _fetch_grants(
        self,
        assignee_name: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]] | None:
        """Query PatentsView for grants in the window.

        Returns the list of patent records on success, ``None`` on any
        upstream failure. Records have at least ``patent_id``,
        ``patent_date``, ``cited_by_count``.
        """
        # PatentsView query: patent_date in [start, end] AND assignee_organization == name.
        # The 'q' param is JSON-encoded query; 'f' selects fields; 'o' orders.
        query = {
            "_and": [
                {"_gte": {"patent_date": start.strftime("%Y-%m-%d")}},
                {"_lte": {"patent_date": end.strftime("%Y-%m-%d")}},
                {"assignees.assignee_organization": assignee_name},
            ]
        }
        fields = ["patent_id", "patent_date", "cited_by_count"]
        # Cap results to keep response size bounded; ~250 grants per
        # quarter is the realistic ceiling for the heaviest patenters.
        size = 250
        body = {
            "q": query,
            "f": fields,
            "s": [{"patent_date": "desc"}],
            "o": {"size": size},
        }

        try:
            resp = await self._client.post(
                f"{PATENTSVIEW_BASE}/patent",
                json=body,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            logger.info("USPTO: HTTP error for %s: %s", assignee_name, exc)
            return None

        if resp.status_code != 200:
            logger.info("USPTO: %s returned %d", assignee_name, resp.status_code)
            return None

        try:
            data = resp.json()
        except ValueError:
            logger.info("USPTO: %s returned non-JSON body", assignee_name)
            return None

        return _extract_patents(data)


def _extract_patents(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Pull the patent list out of a PatentsView response.

    PatentsView wraps results in ``{"patents": [...], "count": N}``.
    Empty list on missing/malformed payload.
    """
    patents = data.get("patents")
    if not isinstance(patents, list):
        return []
    return patents


def _aggregate_grants(grants: list[dict[str, Any]]) -> dict[str, float]:
    """Aggregate quarterly grants into per-assignee summary metrics."""
    n = len(grants)
    if n == 0:
        return {
            "n_grants": 0.0,
            "mean_citations": 0.0,
            "median_grant_age_days": 0.0,
        }

    citations: list[float] = []
    ages: list[float] = []
    now = datetime.now(UTC)

    for g in grants:
        c = _as_float(g.get("cited_by_count"))
        if c is not None:
            citations.append(c)
        date_str = g.get("patent_date")
        if isinstance(date_str, str):
            try:
                d = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
            except ValueError:
                continue
            ages.append((now - d).days)

    mean_cit = sum(citations) / len(citations) if citations else 0.0
    median_age = _median(ages) if ages else 0.0
    return {
        "n_grants": float(n),
        "mean_citations": float(mean_cit),
        "median_grant_age_days": float(median_age),
    }


def _median(xs: list[float]) -> float:
    """Pure-stdlib median (no numpy import for one call)."""
    if not xs:
        return 0.0
    s = sorted(xs)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

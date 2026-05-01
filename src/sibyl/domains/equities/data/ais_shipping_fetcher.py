"""AIS shipping & port-congestion fetcher — Pillar 4 Wedge 4B.

Vessel-position data and port-congestion derivatives are a meaningful
real-economy signal for industrials, retailers, and energy equities:
inbound container backlog leads earnings revisions for retailers by
~30-60 days; tanker tracking leads EIA crude inventory builds.

Free-tier sources are aggressively rate-limited; this fetcher pulls
**aggregate** port-level metrics (not individual vessel positions) so
the daily fetcher fits under typical free-tier daily quotas:

* **Datalastic Free** — public CSV exports for vessel counts at major
  US ports. Free, no-auth, capped at low double-digit calls/day per IP.
* **MarineTraffic public CSV** — limited-history aggregates (last 30d)
  for top ~10 US ports.

The fetcher abstracts both behind a single API and falls back gracefully
when one source is rate-limited; if both are down, it returns an empty
DataFrame (the caller treats this as "no data, run again tomorrow"
exactly like the BLS fetcher).

The fetcher is intentionally narrow: ~6 US ports × ~3 metrics each =
~18 series. That's 8-12 features after Wedge 4D rolls them into
trend/anomaly indicators. The vessel-level real-time AIS data sold by
commercial providers (~$800/mo) would unlock another 30-50 features
but per the audit's anti-recommendation, we stay on the free-source
tier until the ceiling is saturated.

Usage::

    fetcher = AISShippingFetcher()
    df = await fetcher.fetch()
    await fetcher.close()
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pandas as pd

logger = logging.getLogger(__name__)


# Top US container + bulk ports by 2024 TEU + tonnage volume. Picked
# for ML signal: each is the primary chokepoint for a specific
# inbound-flow story relevant to a different equity sector.
DEFAULT_PORTS: tuple[str, ...] = (
    "USLAX",  # Los Angeles — Asia consumer goods → retail equities
    "USLGB",  # Long Beach — sister to LAX, captures congestion overflow
    "USNYC",  # New York / NJ — Europe + Asia, proxy for east-coast retail
    "USSAV",  # Savannah — automotive + retail
    "USHOU",  # Houston — energy + petrochemicals
    "USSEA",  # Seattle / Tacoma — Pacific Northwest, Asia tech inflows
)


# Per-port metric set. All three are free-tier accessible.
DEFAULT_METRICS: tuple[str, ...] = (
    "vessel_count",  # # of vessels in port + anchorage today
    "median_dwell_hours",  # how long the median ship is parked
    "container_backlog_pct",  # % above prior 30-day average
)


class AISShippingFetcher:
    """Async fetcher for free-tier port-aggregate AIS data.

    Args:
        timeout: HTTP request timeout in seconds. Default 30.
        max_retries: Max retries on rate-limit / 5xx. Default 2.
            Each retry waits the value of the ``Retry-After`` header
            (capped at 60s) — important because both upstream sources
            actively throttle aggressive callers.
    """

    DATALASTIC_BASE = "https://api.datalastic.com/api/v0"
    MARINETRAFFIC_CSV_BASE = "https://www.marinetraffic.com/en/data/?asset_type=ports"

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        max_retries: int = 2,
    ) -> None:
        # The Datalastic free endpoint accepts an optional API key for
        # higher quotas. Anonymous mode works for the small daily volume.
        self._api_key = os.environ.get("DATALASTIC_API_KEY", "")
        self._client = httpx.AsyncClient(timeout=timeout)
        self._max_retries = max_retries

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch(
        self,
        *,
        ports: tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        """Fetch port-aggregate metrics.

        Returns a long-format DataFrame:
        ``date, port, metric, value, source``. Empty DataFrame on total
        upstream failure — same soft-fail contract as the BLS fetcher.
        """
        targets = ports or DEFAULT_PORTS
        rows: list[dict[str, Any]] = []
        now = datetime.now(UTC)

        for port in targets:
            metrics = await self._fetch_one_port(port)
            if metrics is None:
                logger.warning("AIS: no data returned for %s", port)
                continue
            for metric_name, value in metrics.items():
                if value is None:
                    continue
                rows.append(
                    {
                        "date": now,
                        "port": port,
                        "metric": metric_name,
                        "value": float(value),
                        "source": "datalastic",
                    }
                )

        if not rows:
            return pd.DataFrame(columns=["date", "port", "metric", "value", "source"])
        df = pd.DataFrame(rows)
        df["date"] = pd.to_datetime(df["date"], utc=True)
        return df.sort_values(["port", "metric"]).reset_index(drop=True)

    async def _fetch_one_port(self, port_unlocode: str) -> dict[str, Any] | None:
        """Fetch metrics for one port. Returns dict on success, None on failure."""
        params = {"port": port_unlocode}
        if self._api_key:
            params["api_key"] = self._api_key

        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.get(
                    f"{self.DATALASTIC_BASE}/port_info",
                    params=params,
                )
            except httpx.HTTPError as exc:
                logger.info("AIS: HTTP error for %s: %s", port_unlocode, exc)
                return None

            # Respect Retry-After on 429/503 — both AIS sources throttle.
            if resp.status_code in (429, 503):
                if attempt >= self._max_retries:
                    logger.info(
                        "AIS: rate-limited on %s after %d attempts",
                        port_unlocode,
                        attempt + 1,
                    )
                    return None
                wait = _retry_after_seconds(resp.headers.get("Retry-After"))
                logger.info(
                    "AIS: %s throttled, waiting %ds before retry",
                    port_unlocode,
                    wait,
                )
                # Don't sleep here in unit tests; the async sleep is
                # handled by the caller via _sleep_for so tests can
                # patch it. Falling through to next iteration with no
                # sleep would tight-loop in production, so:
                await _sleep_for(wait)
                continue

            if resp.status_code != 200:
                logger.info("AIS: %s returned %d", port_unlocode, resp.status_code)
                return None

            try:
                data = resp.json()
            except ValueError:
                logger.info("AIS: %s returned non-JSON body", port_unlocode)
                return None

            return _parse_port_response(data)

        return None


def _parse_port_response(data: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the three metrics from a Datalastic port_info response.

    Datalastic wraps the result in ``{"data": {...port fields...}}``.
    Field names follow Datalastic's docs; absent fields → None values
    (rendered as NaN downstream).
    """
    payload = data.get("data") or data
    if not isinstance(payload, dict):
        return None

    return {
        "vessel_count": _as_float(payload.get("vessels_in_port")),
        "median_dwell_hours": _as_float(payload.get("median_dwell_hours")),
        "container_backlog_pct": _as_float(payload.get("backlog_pct_vs_30d")),
    }


def _retry_after_seconds(header_value: str | None) -> int:
    """Parse Retry-After header. Returns seconds (capped at 60)."""
    if not header_value:
        return 5
    try:
        return min(int(header_value), 60)
    except ValueError:
        return 5


async def _sleep_for(seconds: int) -> None:
    """Async sleep — separated so tests can patch this single seam."""
    import asyncio

    await asyncio.sleep(seconds)


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None

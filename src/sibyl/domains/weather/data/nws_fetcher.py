"""Fetch observed weather data from NWS (National Weather Service) API.

NWS provides free, no-key-required daily climate reports — the settlement
source for Kalshi weather contracts.

Usage:
    fetcher = NWSFetcher()
    obs = await fetcher.fetch_observation("CHI", "2026-01-15")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC
from typing import Any

import httpx

logger = logging.getLogger(__name__)

NWS_BASE = "https://api.weather.gov"

# NWS observation station IDs for each Kalshi city.
# These are the primary ASOS/AWOS stations used for settlement.
CITY_STATIONS: dict[str, str] = {
    "NYC": "KNYC",
    "CHI": "KORD",
    "LAX": "KLAX",
    "DFW": "KDFW",
    "DEN": "KDEN",
    "MIA": "KMIA",
    "PHX": "KPHX",
    "SEA": "KSEA",
    "ATL": "KATL",
    "BOS": "KBOS",
    "MSP": "KMSP",
    "DTW": "KDTW",
    "STL": "KSTL",
    "SFO": "KSFO",
    "DCA": "KDCA",
}


@dataclass
class ObservationData:
    """Observed weather for a city and date (from NWS)."""

    city: str
    target_date: str
    observed_high_f: float | None
    observed_low_f: float | None
    precipitation_in: float | None
    snowfall_in: float | None


class NWSFetcher:
    """Fetch historical weather observations from NWS API.

    Used for:
    1. Settlement verification (what actually happened)
    2. Bias correction training (forecast vs observed residuals)
    """

    def __init__(self, *, timeout: float = 15.0) -> None:
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": "(sibyl, contact@example.com)"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_observation(
        self,
        city: str,
        target_date: str,
    ) -> ObservationData:
        """Fetch observed high/low for a city and date.

        Args:
            city: Kalshi city code (e.g., "CHI").
            target_date: ISO date string (e.g., "2026-01-15").

        Returns:
            ObservationData with observed temperatures.
        """
        station = CITY_STATIONS.get(city.upper())
        if station is None:
            logger.warning("Unknown city for NWS: %s", city)
            return ObservationData(
                city=city,
                target_date=target_date,
                observed_high_f=None,
                observed_low_f=None,
                precipitation_in=None,
                snowfall_in=None,
            )

        try:
            # NWS observations endpoint
            # Expand query window by 12 hours in each direction to capture
            # late-night local observations that fall on a different UTC date
            # (e.g. 11 PM EST = 4 AM next day UTC).
            from datetime import datetime as _dt
            from datetime import timedelta

            _start = _dt.fromisoformat(target_date).replace(tzinfo=UTC) - timedelta(hours=12)
            _end = _dt.fromisoformat(target_date).replace(tzinfo=UTC) + timedelta(hours=36)
            resp = await self._client.get(
                f"{NWS_BASE}/stations/{station}/observations",
                params={
                    "start": _start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "end": _end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("NWS fetch failed for %s/%s: %s", city, target_date, exc)
            return ObservationData(
                city=city,
                target_date=target_date,
                observed_high_f=None,
                observed_low_f=None,
                precipitation_in=None,
                snowfall_in=None,
            )

        return self._parse_observations(city, target_date, data)

    @staticmethod
    def _parse_observations(
        city: str,
        target_date: str,
        data: dict[str, Any],
    ) -> ObservationData:
        """Extract high/low temperatures from NWS observation features."""
        features = data.get("features", [])
        if not features:
            return ObservationData(
                city=city,
                target_date=target_date,
                observed_high_f=None,
                observed_low_f=None,
                precipitation_in=None,
                snowfall_in=None,
            )

        temps_c: list[float] = []
        for feat in features:
            props = feat.get("properties", {})
            temp_val = props.get("temperature", {})
            if isinstance(temp_val, dict):
                val = temp_val.get("value")
                if val is not None:
                    temps_c.append(float(val))

        if not temps_c:
            return ObservationData(
                city=city,
                target_date=target_date,
                observed_high_f=None,
                observed_low_f=None,
                precipitation_in=None,
                snowfall_in=None,
            )

        high_c = max(temps_c)
        low_c = min(temps_c)

        # Parse precipitation from hourly observations
        precip_mm_total = 0.0
        snow_mm_total = 0.0
        has_precip = False
        has_snow = False
        for feat in features:
            props = feat.get("properties", {})
            # precipitationLastHour: {unitCode: "wmoUnit:mm", value: float}
            precip_val = props.get("precipitationLastHour", {})
            if isinstance(precip_val, dict):
                val = precip_val.get("value")
                if val is not None:
                    precip_mm_total += max(float(val), 0.0)
                    has_precip = True
            # snowfallLastHour: same structure
            snow_val = props.get("snowfallLastHour", {})
            if isinstance(snow_val, dict):
                val = snow_val.get("value")
                if val is not None:
                    snow_mm_total += max(float(val), 0.0)
                    has_snow = True

        precip_in = round(precip_mm_total / 25.4, 2) if has_precip else None
        snow_in = round(snow_mm_total / 25.4, 1) if has_snow else None

        return ObservationData(
            city=city,
            target_date=target_date,
            observed_high_f=round(high_c * 9 / 5 + 32, 1),
            observed_low_f=round(low_c * 9 / 5 + 32, 1),
            precipitation_in=precip_in,
            snowfall_in=snow_in,
        )

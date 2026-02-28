"""Fetch current surface observations (METAR) from NWS for nowcasting.

When morning temperature is 5F above the forecast low, the low contract
is mispriced. This fetcher provides the current observation data to
enable trajectory-based nowcast corrections.

NWS METAR API: https://api.weather.gov/stations/{station}/observations/latest

Usage:
    fetcher = METARFetcher()
    obs = await fetcher.fetch_latest("CHI")
    if obs is not None:
        print(f"Current temp: {obs.temp_f}°F")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

logger = logging.getLogger(__name__)

# Map Kalshi city codes to NWS station IDs (primary airport METAR stations)
CITY_STATIONS: dict[str, str] = {
    "ATL": "KATL",
    "BOS": "KBOS",
    "CHI": "KORD",
    "DCA": "KDCA",
    "DEN": "KDEN",
    "DFW": "KDFW",
    "DTW": "KDTW",
    "LAX": "KLAX",
    "MIA": "KMIA",
    "MSP": "KMSP",
    "NYC": "KJFK",
    "PHX": "KPHX",
    "SEA": "KSEA",
    "SFO": "KSFO",
    "STL": "KSTL",
}


@dataclass
class METARObservation:
    """Current surface observation from a METAR station."""

    city: str
    station_id: str
    temp_f: float | None = None
    dewpoint_f: float | None = None
    wind_speed_mph: float | None = None
    wind_gust_mph: float | None = None
    wind_direction_deg: float | None = None
    humidity_pct: float | None = None
    pressure_mb: float | None = None
    visibility_miles: float | None = None
    timestamp: str = ""


class METARFetcher:
    """Fetch latest METAR observations from NWS API.

    NWS API is free, no API key required, rate-limited to ~5 req/s.
    """

    NWS_BASE = "https://api.weather.gov/stations"

    def __init__(self, *, timeout: float = 10.0) -> None:
        transport = httpx.AsyncHTTPTransport(retries=2)
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": "sibyl-weather/1.0", "Accept": "application/geo+json"},
        )

    async def close(self) -> None:
        await self._client.aclose()

    async def fetch_latest(self, city: str) -> METARObservation | None:
        """Fetch the latest METAR observation for a city.

        Args:
            city: Kalshi city code (e.g., "CHI").

        Returns:
            METARObservation with current conditions, or None on failure.
        """
        station = CITY_STATIONS.get(city.upper())
        if station is None:
            logger.debug("No METAR station for %s", city)
            return None

        try:
            url = f"{self.NWS_BASE}/{station}/observations/latest"
            resp = await self._client.get(url)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("METAR fetch failed for %s (%s): %s", city, station, exc)
            return None

        return self._parse_response(city, station, data)

    @staticmethod
    def _parse_response(
        city: str,
        station: str,
        data: dict,
    ) -> METARObservation | None:
        """Parse NWS observation JSON into METARObservation."""
        props = data.get("properties", {})
        if not props:
            return None

        def _c_to_f(val: dict | None) -> float | None:
            """Convert NWS temperature (Celsius dict) to Fahrenheit."""
            if val is None:
                return None
            c = val.get("value")
            if c is None:
                return None
            return float(round(c * 9.0 / 5.0 + 32.0, 1))

        def _extract_value(val: dict | None) -> float | None:
            if val is None:
                return None
            return val.get("value")

        # Wind: NWS gives km/h, convert to mph
        wind_kmh = _extract_value(props.get("windSpeed"))
        wind_mph = round(wind_kmh * 0.621371, 1) if wind_kmh is not None else None

        gust_kmh = _extract_value(props.get("windGust"))
        gust_mph = round(gust_kmh * 0.621371, 1) if gust_kmh is not None else None

        # Visibility: NWS gives meters, convert to miles
        vis_m = _extract_value(props.get("visibility"))
        vis_mi = round(vis_m / 1609.344, 1) if vis_m is not None else None

        # Pressure: NWS gives Pa, convert to mb
        press_pa = _extract_value(props.get("barometricPressure"))
        press_mb = round(press_pa / 100.0, 1) if press_pa is not None else None

        return METARObservation(
            city=city,
            station_id=station,
            temp_f=_c_to_f(props.get("temperature")),
            dewpoint_f=_c_to_f(props.get("dewpoint")),
            wind_speed_mph=wind_mph,
            wind_gust_mph=gust_mph,
            wind_direction_deg=_extract_value(props.get("windDirection")),
            humidity_pct=_extract_value(props.get("relativeHumidity")),
            pressure_mb=press_mb,
            visibility_miles=vis_mi,
            timestamp=props.get("timestamp", ""),
        )

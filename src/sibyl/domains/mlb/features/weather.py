"""Weather feature extractor for MLB game prediction.

Provides game-time weather conditions (temperature, wind, humidity,
precipitation) for open-air stadiums and fixed neutral values for
domed/retractable-roof venues.  Weather is a well-documented factor in
MLB run environments — hot, humid, wind-out games produce more HR.

Historical weather data is fetched from the Open-Meteo Archive API
during training data preparation (see ``fetch_historical_weather``).
At extraction time, pre-fetched weather is passed via ``weather_df``
to avoid live API calls in the hot path.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date

import httpx
import pandas as pd

logger = logging.getLogger(__name__)

_WEATHER_CACHE_TTL = 3600  # 1-hour cache for live weather

# ---------------------------------------------------------------------------
# MLB stadium coordinates — (latitude, longitude) for all 30 teams
# ---------------------------------------------------------------------------

_STADIUMS: dict[str, tuple[float, float]] = {
    "ARI": (33.4455, -112.0667),  # Chase Field
    "ATL": (33.8907, -84.4677),  # Truist Park
    "BAL": (39.2839, -76.6217),  # Camden Yards
    "BOS": (42.3467, -71.0972),  # Fenway Park
    "CHC": (41.9484, -87.6553),  # Wrigley Field
    "CHW": (41.8299, -87.6338),  # Guaranteed Rate
    "CIN": (39.0975, -84.5069),  # Great American
    "CLE": (41.4962, -81.6852),  # Progressive Field
    "COL": (39.7561, -104.9942),  # Coors Field
    "DET": (42.3390, -83.0485),  # Comerica Park
    "HOU": (29.7572, -95.3555),  # Minute Maid (retractable)
    "KC": (39.0517, -94.4803),  # Kauffman Stadium
    "LAA": (33.8003, -117.8827),  # Angel Stadium
    "LAD": (34.0739, -118.2400),  # Dodger Stadium
    "MIA": (25.7781, -80.2196),  # loanDepot Park (retractable)
    "MIL": (43.0280, -87.9712),  # American Family Field (retractable)
    "MIN": (44.9818, -93.2775),  # Target Field
    "NYM": (40.7571, -73.8458),  # Citi Field
    "NYY": (40.8296, -73.9262),  # Yankee Stadium
    "OAK": (37.7516, -122.2005),  # Oakland Coliseum
    "PHI": (39.9061, -75.1665),  # Citizens Bank Park
    "PIT": (40.4469, -80.0058),  # PNC Park
    "SD": (32.7073, -117.1566),  # Petco Park
    "SEA": (47.5914, -122.3325),  # T-Mobile Park (retractable)
    "SF": (37.7786, -122.3893),  # Oracle Park
    "STL": (38.6226, -90.1928),  # Busch Stadium
    "TB": (27.7682, -82.6534),  # Tropicana Field (dome)
    "TEX": (32.7512, -97.0832),  # Globe Life Field (retractable)
    "TOR": (43.6414, -79.3894),  # Rogers Centre (retractable)
    "WAS": (38.8730, -77.0074),  # Nationals Park
}

# Fully enclosed domes / retractable roofs (weather has minimal effect)
_DOME_STADIUMS = frozenset({"TB", "MIA", "ARI", "TEX", "MIL", "HOU", "SEA", "TOR"})

# Neutral dome values
_DOME_TEMP_F = 72.0
_DOME_WIND_MPH = 0.0
_DOME_HUMIDITY = 50.0

# Standard outfield bearing (degrees from north, ~200° = south-southwest,
# approximation for center field direction across most stadiums).
_OUTFIELD_BEARING_DEG = 200.0

# Open-Meteo historical archive endpoint (free, no key required).
_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

# Open-Meteo forecast endpoint (free, no key required).
_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"


class WeatherFeatureExtractor:
    """Extract game-time weather features for an MLB game.

    For dome/retractable-roof stadiums, returns fixed neutral values.
    For open-air stadiums, looks up pre-fetched weather from
    ``weather_df``.  If no weather data is available, returns NaN for
    weather-dependent features (XGBoost handles NaN natively).

    Features (7):
        temperature_f       — Air temperature (Fahrenheit)
        wind_speed_mph      — Wind speed (mph)
        wind_hr_component   — Wind component toward batter (positive = HR tailwind)
        humidity_pct        — Relative humidity (0-100)
        precip_prob         — Precipitation probability (0-100)
        is_dome             — 1.0 for dome/retractable, 0.0 otherwise
        temp_wind_interaction — temperature_f * wind_hr_component / 100
    """

    def extract(
        self,
        game: dict,
        weather_df: pd.DataFrame | None = None,
    ) -> dict[str, float | None]:
        """Extract weather features for a game.

        Args:
            game: Dict with keys: home_team, game_date.
            weather_df: Optional pre-fetched weather data with columns:
                game_date, team, temperature_f, wind_speed_mph,
                wind_direction_deg, humidity_pct, precip_prob.

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        home_team = game.get("home_team", "")

        # Unknown team → all NaN
        if home_team not in _STADIUMS:
            return features

        # Dome stadiums → fixed neutral values
        if home_team in _DOME_STADIUMS:
            features["temperature_f"] = _DOME_TEMP_F
            features["wind_speed_mph"] = _DOME_WIND_MPH
            features["wind_hr_component"] = 0.0
            features["humidity_pct"] = _DOME_HUMIDITY
            features["precip_prob"] = 0.0
            features["is_dome"] = 1.0
            features["temp_wind_interaction"] = 0.0
            return features

        # Open-air stadium
        features["is_dome"] = 0.0

        if weather_df is None or weather_df.empty:
            return features

        # Look up weather for this team and date
        game_date = game.get("game_date")
        if game_date is None:
            return features

        if isinstance(game_date, date):
            date_str = game_date.isoformat()
        else:
            date_str = str(game_date)

        # Normalize weather_df dates for comparison
        df = weather_df.copy()
        if "game_date" in df.columns:
            df["_date_str"] = pd.to_datetime(df["game_date"]).dt.date.astype(str)
        else:
            return features

        if "team" not in df.columns:
            return features

        match = df[(df["team"] == home_team) & (df["_date_str"] == date_str)]
        if match.empty:
            return features

        row = match.iloc[0]

        temp = _safe_float(row.get("temperature_f"))
        wind = _safe_float(row.get("wind_speed_mph"))
        wind_dir = _safe_float(row.get("wind_direction_deg"))
        humidity = _safe_float(row.get("humidity_pct"))
        precip = _safe_float(row.get("precip_prob"))

        features["temperature_f"] = temp
        features["wind_speed_mph"] = wind

        # Compute HR wind component: positive = tailwind toward outfield
        if (  # noqa: E501
            wind is not None
            and not math.isnan(wind)
            and wind_dir is not None
            and not math.isnan(wind_dir)
        ):
            features["wind_hr_component"] = _wind_hr_component(wind, wind_dir)
        else:
            features["wind_hr_component"] = nan

        features["humidity_pct"] = humidity

        # Clamp precip_prob to [0, 100]
        if precip is not None and not math.isnan(precip):
            features["precip_prob"] = max(0.0, min(100.0, precip))
        else:
            features["precip_prob"] = nan

        # Interaction term
        hr_comp = features["wind_hr_component"]
        if (
            temp is not None
            and not math.isnan(temp)
            and hr_comp is not None
            and not math.isnan(hr_comp)
        ):
            features["temp_wind_interaction"] = temp * hr_comp / 100.0
        else:
            features["temp_wind_interaction"] = nan

        return features

    def __init__(self) -> None:
        self._today_cache: pd.DataFrame | None = None
        self._today_cache_time: float = 0.0

    def _feature_names(self) -> list[str]:
        return [
            "temperature_f",
            "wind_speed_mph",
            "wind_hr_component",
            "humidity_pct",
            "precip_prob",
            "is_dome",
            "temp_wind_interaction",
        ]

    def fetch_today_weather(
        self,
        teams: list[str],
        *,
        game_hour: int = 19,
        timeout: float = 10.0,
    ) -> pd.DataFrame:
        """Fetch today's forecast weather for a list of teams.

        Uses the Open-Meteo forecast API (free, no key).  Dome teams
        get neutral values without an API call.  Results are cached
        for 1 hour.

        Args:
            teams: List of MLB team abbreviations.
            game_hour: Assumed local game start hour (default 19).
            timeout: HTTP timeout in seconds.

        Returns:
            DataFrame with columns: game_date, team, temperature_f,
            wind_speed_mph, wind_direction_deg, humidity_pct, precip_prob.
            Empty DataFrame on total failure.
        """
        now = time.monotonic()
        if self._today_cache is not None and (now - self._today_cache_time) < _WEATHER_CACHE_TTL:
            return self._today_cache

        today = date.today()
        rows: list[dict[str, object]] = []

        for team in teams:
            if team in _DOME_STADIUMS:
                rows.append(
                    {
                        "game_date": today,
                        "team": team,
                        "temperature_f": _DOME_TEMP_F,
                        "wind_speed_mph": _DOME_WIND_MPH,
                        "wind_direction_deg": 0.0,
                        "humidity_pct": _DOME_HUMIDITY,
                        "precip_prob": 0.0,
                    }
                )
                continue

            coords = _STADIUMS.get(team)
            if coords is None:
                continue

            lat, lon = coords
            try:
                resp = httpx.get(
                    _FORECAST_URL,
                    params={
                        "latitude": lat,
                        "longitude": lon,
                        "hourly": (
                            "temperature_2m,wind_speed_10m,wind_direction_10m,"
                            "relative_humidity_2m,precipitation_probability"
                        ),
                        "timezone": "America/New_York",
                        "forecast_days": 1,
                    },
                    timeout=timeout,
                )
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:
                logger.warning("Open-Meteo forecast failed for %s: %s", team, exc)
                continue

            hourly = data.get("hourly", {})
            times = hourly.get("time", [])
            if not times:
                continue

            idx = _find_closest_hour(times, game_hour)

            def _get(key: str) -> float | None:
                values = hourly.get(key, [])
                if idx < len(values) and values[idx] is not None:
                    return float(values[idx])
                return None

            temp_c = _get("temperature_2m")
            temp_f = (temp_c * 9.0 / 5.0 + 32.0) if temp_c is not None else None
            wind_kmh = _get("wind_speed_10m")
            wind_mph = (wind_kmh * 0.621371) if wind_kmh is not None else None

            rows.append(
                {
                    "game_date": today,
                    "team": team,
                    "temperature_f": temp_f,
                    "wind_speed_mph": wind_mph,
                    "wind_direction_deg": _get("wind_direction_10m"),
                    "humidity_pct": _get("relative_humidity_2m"),
                    "precip_prob": _get("precipitation_probability"),
                }
            )

        result = pd.DataFrame(rows) if rows else pd.DataFrame()
        self._today_cache = result
        self._today_cache_time = now
        return result

    @staticmethod
    def fetch_historical_weather(
        team: str,
        game_date: date,
        *,
        game_hour: int = 19,
        timeout: float = 10.0,
    ) -> dict[str, float | None]:
        """Fetch historical weather for a stadium from Open-Meteo Archive API.

        This is intended for training data preparation (batch pre-fetch),
        NOT for real-time extraction.

        Args:
            team: MLB team abbreviation (e.g. "NYY").
            game_date: Date of the game.
            game_hour: Local hour of game start (default 19 for night games,
                use 13 for day games).
            timeout: HTTP request timeout in seconds.

        Returns:
            Dict with keys: temperature_f, wind_speed_mph, wind_direction_deg,
            humidity_pct, precip_prob.  Values are None on fetch failure.
        """
        empty: dict[str, float | None] = {
            "temperature_f": None,
            "wind_speed_mph": None,
            "wind_direction_deg": None,
            "humidity_pct": None,
            "precip_prob": None,
        }

        coords = _STADIUMS.get(team)
        if coords is None:
            logger.warning("Unknown team %s — no stadium coordinates", team)
            return empty

        lat, lon = coords
        date_str = game_date.isoformat()

        params = {
            "latitude": lat,
            "longitude": lon,
            "start_date": date_str,
            "end_date": date_str,
            "hourly": (
                "temperature_2m,wind_speed_10m,wind_direction_10m,"
                "relative_humidity_2m,precipitation_probability"
            ),
            "timezone": "America/New_York",
        }

        try:
            resp = httpx.get(_ARCHIVE_URL, params=params, timeout=timeout)  # type: ignore[arg-type]
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.warning("Open-Meteo fetch failed for %s on %s: %s", team, date_str, exc)
            return empty

        hourly = data.get("hourly", {})
        times = hourly.get("time", [])
        if not times:
            return empty

        # Find the index closest to the target game hour
        idx = _find_closest_hour(times, game_hour)

        def _get(key: str) -> float | None:
            values = hourly.get(key, [])
            if idx < len(values) and values[idx] is not None:
                return float(values[idx])
            return None

        temp_c = _get("temperature_2m")
        temp_f = (temp_c * 9.0 / 5.0 + 32.0) if temp_c is not None else None

        wind_kmh = _get("wind_speed_10m")
        wind_mph = (wind_kmh * 0.621371) if wind_kmh is not None else None

        return {
            "temperature_f": temp_f,
            "wind_speed_mph": wind_mph,
            "wind_direction_deg": _get("wind_direction_10m"),
            "humidity_pct": _get("relative_humidity_2m"),
            "precip_prob": _get("precipitation_probability"),
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_float(val: object) -> float | None:
    """Convert a value to float, returning NaN on failure."""
    if val is None:
        return float("nan")
    try:
        f = float(val)  # type: ignore[arg-type]
        return f
    except (ValueError, TypeError):
        return float("nan")


def _wind_hr_component(wind_speed: float, wind_direction_deg: float) -> float:
    """Compute wind component toward the batter (HR-favorable tailwind).

    A positive value means wind is blowing *out* toward the outfield
    (helping HR).  Negative means wind blowing *in* from the outfield
    (suppressing HR).

    Wind direction is the meteorological convention: degrees the wind
    is coming *from*.  So wind from 0° (north) blowing south.  We
    compute the dot product with the outfield direction.

    Args:
        wind_speed: Wind speed in mph.
        wind_direction_deg: Meteorological wind direction (degrees from north).

    Returns:
        Component in mph (positive = HR tailwind).
    """
    # Wind *from* direction → wind *toward* direction is +180°
    wind_toward_deg = (wind_direction_deg + 180.0) % 360.0
    # Angle difference between wind direction and outfield bearing
    diff_rad = math.radians(wind_toward_deg - _OUTFIELD_BEARING_DEG)
    return wind_speed * math.cos(diff_rad)


def _find_closest_hour(times: list[str], target_hour: int) -> int:
    """Find the index in Open-Meteo time array closest to target_hour.

    Args:
        times: List of ISO time strings like "2025-07-10T19:00".
        target_hour: Target hour (0-23).

    Returns:
        Index of the closest hour.
    """
    best_idx = 0
    best_diff = 999
    for i, t in enumerate(times):
        try:
            hour = int(t.split("T")[1].split(":")[0])
        except (IndexError, ValueError):
            continue
        diff = abs(hour - target_hour)
        if diff < best_diff:
            best_diff = diff
            best_idx = i
    return best_idx

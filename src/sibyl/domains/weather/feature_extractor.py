"""Weather feature extractor — 25 features for XGBoost binary classification.

Transforms a ForecastData instance into a flat feature dict for the
weather XGBoost ensemble model. Features cover:

    Temp (5):      forecast_high_f, forecast_low_f, temp_spread_f,
                   departure_from_norm_f, threshold_offset_f
    Wind (4):      wind_speed_max_mph, wind_gusts_max_mph,
                   wind_direction_sin, wind_direction_cos
    Comfort (2):   apparent_temp_spread_f, wind_chill_delta_f
    Precip (3):    precip_probability_max, precip_sum_in, snowfall_sum_in
    Sun (1):       sunshine_hours
    Cyclical (4):  month_sin, month_cos, day_of_year_sin, day_of_year_cos
    Geographic (2): latitude, city_elevation_m
    Bias (2):      bias_mean_f, bias_std_f
    Meta (2):      days_until_target, is_low_contract

All features are numeric. NaN for missing values (XGBoost handles natively).
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.weather.data.bias_correction import BiasCorrector
    from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData


# Full feature list — keep in sync with extract() body
FEATURE_NAMES: list[str] = [
    "forecast_high_f",
    "forecast_low_f",
    "temp_spread_f",
    "departure_from_norm_f",
    "wind_speed_max_mph",
    "wind_gusts_max_mph",
    "wind_direction_sin",
    "wind_direction_cos",
    "apparent_temp_spread_f",
    "wind_chill_delta_f",
    "precip_probability_max",
    "precip_sum_in",
    "snowfall_sum_in",
    "sunshine_hours",
    "month_sin",
    "month_cos",
    "day_of_year_sin",
    "day_of_year_cos",
    "latitude",
    "city_elevation_m",
    "bias_mean_f",
    "bias_std_f",
    "days_until_target",
    "is_low_contract",
    "threshold_offset_f",
]


# Approximate city elevations in meters (USGS)
_CITY_ELEVATION_M: dict[str, float] = {
    "NYC": 10.0,
    "CHI": 181.0,
    "LAX": 32.0,
    "DFW": 170.0,
    "DEN": 1609.0,
    "MIA": 2.0,
    "PHX": 331.0,
    "SEA": 56.0,
    "ATL": 320.0,
    "BOS": 6.0,
    "MSP": 253.0,
    "DTW": 189.0,
    "STL": 142.0,
    "SFO": 4.0,
    "DCA": 6.0,
}

# Approximate monthly normal highs (°F) per city — used for departure calc
# Values are rough climatological means; exact values not critical for ML features
_MONTHLY_NORMAL_HIGH: dict[str, list[float]] = {
    "NYC": [39, 42, 50, 62, 72, 81, 85, 84, 76, 65, 54, 43],
    "CHI": [31, 35, 46, 59, 70, 80, 84, 82, 75, 62, 48, 35],
    "LAX": [68, 69, 70, 72, 74, 78, 84, 85, 83, 78, 73, 68],
    "DFW": [56, 60, 68, 76, 84, 93, 97, 97, 89, 78, 67, 57],
    "DEN": [45, 47, 55, 62, 71, 82, 90, 88, 80, 66, 53, 44],
    "MIA": [76, 78, 80, 83, 87, 89, 91, 91, 89, 86, 82, 78],
    "PHX": [67, 71, 77, 86, 95, 104, 106, 104, 100, 89, 76, 66],
    "SEA": [46, 49, 53, 58, 64, 70, 76, 76, 71, 60, 51, 45],
    "ATL": [52, 56, 64, 73, 80, 87, 89, 88, 83, 73, 63, 53],
    "BOS": [36, 39, 46, 57, 67, 76, 82, 80, 73, 62, 52, 41],
    "MSP": [23, 28, 40, 56, 69, 79, 83, 81, 72, 58, 41, 27],
    "DTW": [32, 35, 45, 58, 69, 79, 83, 81, 74, 61, 48, 36],
    "STL": [40, 45, 56, 67, 77, 86, 90, 88, 81, 69, 56, 43],
    "SFO": [57, 60, 63, 65, 67, 70, 71, 72, 73, 70, 63, 57],
    "DCA": [43, 47, 56, 67, 76, 85, 89, 87, 80, 69, 58, 47],
}


class WeatherFeatureExtractor:
    """Extract 25 numeric features from a ForecastData for XGBoost.

    Usage:
        extractor = WeatherFeatureExtractor(bias_corrector=corrector)
        features = extractor.extract(forecast, target_date="2026-01-15")
    """

    def __init__(self, *, bias_corrector: BiasCorrector | None = None) -> None:
        self._bias = bias_corrector

    def extract(
        self,
        forecast: ForecastData,
        *,
        target_date: str = "",
        forecast_date: str = "",
        is_low_contract: bool = False,
        threshold_offset: float = 0.0,
    ) -> dict[str, Any]:
        """Extract feature dict from a ForecastData instance.

        Args:
            forecast: ForecastData with all available fields.
            target_date: ISO date of the forecast target (YYYY-MM-DD).
            forecast_date: ISO date the forecast was issued.
            is_low_contract: True if this is a daily_low contract.
            threshold_offset: threshold minus forecast_temp (encodes
                how far the strike is from the forecast).

        Returns:
            Dict mapping feature name → float (NaN for missing).
        """
        nan = float("nan")
        features: dict[str, Any] = {}

        # --- Temperature features ---
        high = forecast.forecast_high_f
        low = forecast.forecast_low_f
        features["forecast_high_f"] = high if high is not None else nan
        features["forecast_low_f"] = low if low is not None else nan
        features["temp_spread_f"] = (
            (high - low) if high is not None and low is not None else nan
        )
        features["departure_from_norm_f"] = self._departure(
            forecast.city, target_date, high,
        )

        # --- Wind features ---
        features["wind_speed_max_mph"] = _or_nan(forecast.wind_speed_max_mph)
        features["wind_gusts_max_mph"] = _or_nan(forecast.wind_gusts_max_mph)
        wind_dir = forecast.wind_direction_dominant_deg
        if wind_dir is not None:
            rad = math.radians(wind_dir)
            features["wind_direction_sin"] = math.sin(rad)
            features["wind_direction_cos"] = math.cos(rad)
        else:
            features["wind_direction_sin"] = nan
            features["wind_direction_cos"] = nan

        # --- Comfort features ---
        app_max = forecast.apparent_temp_max_f
        app_min = forecast.apparent_temp_min_f
        features["apparent_temp_spread_f"] = (
            (app_max - app_min)
            if app_max is not None and app_min is not None
            else nan
        )
        features["wind_chill_delta_f"] = (
            (low - app_min)
            if low is not None and app_min is not None
            else nan
        )

        # --- Precipitation features ---
        features["precip_probability_max"] = _or_nan(
            forecast.precip_probability_max,
        )
        features["precip_sum_in"] = _or_nan(forecast.precip_sum_in)
        features["snowfall_sum_in"] = _or_nan(forecast.snowfall_sum_in)

        # --- Sunshine ---
        sun_s = forecast.sunshine_duration_s
        features["sunshine_hours"] = sun_s / 3600.0 if sun_s is not None else nan

        # --- Cyclical date features ---
        month, day_of_year = _parse_date_parts(target_date)
        features["month_sin"] = math.sin(2 * math.pi * month / 12)
        features["month_cos"] = math.cos(2 * math.pi * month / 12)
        features["day_of_year_sin"] = math.sin(2 * math.pi * day_of_year / 365)
        features["day_of_year_cos"] = math.cos(2 * math.pi * day_of_year / 365)

        # --- Geographic features ---
        from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS

        coords = CITY_COORDS.get(forecast.city.upper())
        features["latitude"] = coords[0] if coords else nan
        features["city_elevation_m"] = _CITY_ELEVATION_M.get(
            forecast.city.upper(), nan,
        )

        # --- Bias correction features ---
        if self._bias is not None:
            city_biases = self._bias._biases.get(forecast.city.upper(), {})
            season = "summer" if 5 <= month <= 9 else "winter"
            sb = city_biases.get(season)
            if sb:
                features["bias_mean_f"] = sb.bias_mean
                features["bias_std_f"] = sb.bias_std
            else:
                features["bias_mean_f"] = 0.0
                features["bias_std_f"] = 5.0
        else:
            features["bias_mean_f"] = 0.0
            features["bias_std_f"] = 5.0

        # --- Meta features ---
        features["days_until_target"] = _days_between(forecast_date, target_date)
        features["is_low_contract"] = 1.0 if is_low_contract else 0.0

        # --- Threshold offset ---
        features["threshold_offset_f"] = threshold_offset

        return features

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _departure(
        city: str, target_date: str, forecast_temp: float | None,
    ) -> float:
        """Departure from monthly climatological normal high."""
        if forecast_temp is None:
            return float("nan")
        normals = _MONTHLY_NORMAL_HIGH.get(city.upper())
        if normals is None:
            return float("nan")
        try:
            month = int(target_date.split("-")[1])
        except (IndexError, ValueError):
            return float("nan")
        return forecast_temp - normals[month - 1]


def _or_nan(val: float | None) -> float:
    """Return val or NaN if None."""
    return val if val is not None else float("nan")


def _parse_date_parts(date_str: str) -> tuple[int, int]:
    """Extract (month, day_of_year) from ISO date string."""
    try:
        parts = date_str.split("-")
        month = int(parts[1])
        day = int(parts[2])
        # Approximate day of year
        _MONTH_DAYS = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
        day_of_year = _MONTH_DAYS[month - 1] + day
        return month, day_of_year
    except (IndexError, ValueError):
        return 1, 1


def _days_between(date1: str, date2: str) -> float:
    """Days between two ISO date strings. Returns NaN on parse failure."""
    try:
        from datetime import date

        d1 = date.fromisoformat(date1)
        d2 = date.fromisoformat(date2)
        return float(abs((d2 - d1).days))
    except (ValueError, TypeError):
        return float("nan")

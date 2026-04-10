"""Weather feature extractor — 58 features for XGBoost binary classification.

Transforms a ForecastData instance into a flat feature dict for the
weather XGBoost ensemble model. Features cover:

    Temp (5):      forecast_high_f, forecast_low_f, temp_spread_f,
                   departure_from_norm_f, threshold_offset_f
    Wind (5):      wind_speed_max_mph, wind_gusts_max_mph,
                   wind_direction_sin, wind_direction_cos, wind_gust_ratio
    Comfort (4):   apparent_temp_max_f, apparent_temp_min_f,
                   apparent_temp_spread_f, wind_chill_delta_f
    Precip (5):    precip_probability_max, precip_probability_mean,
                   precip_prob_spread, precip_sum_in, snowfall_sum_in
    Sun/Atmo (3):  sunshine_hours, daylight_hours, et0_evapotranspiration_mm
    Cyclical (4):  month_sin, month_cos, day_of_year_sin, day_of_year_cos
    Geographic (3): latitude, longitude, city_elevation_m
    Bias (2):      bias_mean_f, bias_std_f
    Meta (3):      days_until_target, forecast_lead_hours, is_low_contract
    Precip dur (1): precip_hours
    Ensemble (6):  ensemble_temp_std, ensemble_temp_iqr, ensemble_agreement,
                   ensemble_skew, ensemble_precip_prob_any, ensemble_spread_ratio
    ECMWF (9):     ecmwf_high_f, ecmwf_low_f, ecmwf_precip_sum_in,
                   ecmwf_wind_speed_max_mph, ecmwf_gfs_high_diff,
                   ecmwf_gfs_low_diff, nwp_consensus_high_f,
                   nwp_disagreement_f, nwp_ensemble_vs_deterministic
    HRRR (4):      hrrr_high_f, hrrr_low_f, hrrr_gfs_diff,
                   hrrr_wind_speed_max_mph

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
    "departure_from_norm_low_f",
    "wind_speed_max_mph",
    "wind_gusts_max_mph",
    "wind_direction_sin",
    "wind_direction_cos",
    "wind_gust_ratio",
    "apparent_temp_max_f",
    "apparent_temp_min_f",
    "apparent_temp_spread_f",
    "wind_chill_delta_f",
    "precip_probability_max",
    "precip_probability_mean",
    "precip_prob_spread",
    "precip_sum_in",
    "snowfall_sum_in",
    "precip_hours",
    "sunshine_hours",
    "daylight_hours",
    "et0_evapotranspiration_mm",
    "month_sin",
    "month_cos",
    "day_of_year_sin",
    "day_of_year_cos",
    "latitude",
    "longitude",
    "city_elevation_m",
    "bias_mean_f",
    "bias_std_f",
    "days_until_target",
    "forecast_lead_hours",
    "is_low_contract",
    "threshold_offset_f",
    # Ensemble uncertainty features (NaN when ensemble data unavailable)
    "ensemble_temp_std",
    "ensemble_temp_iqr",
    "ensemble_agreement",
    "ensemble_skew",
    "ensemble_precip_prob_any",
    "ensemble_spread_ratio",
    # ECMWF + NWP consensus features (NaN when ECMWF data unavailable)
    "ecmwf_high_f",
    "ecmwf_low_f",
    "ecmwf_precip_sum_in",
    "ecmwf_wind_speed_max_mph",
    "ecmwf_gfs_high_diff",
    "ecmwf_gfs_low_diff",
    "nwp_consensus_high_f",
    "nwp_disagreement_f",
    "nwp_ensemble_vs_deterministic",
    # HRRR 3km short-range features (NaN when HRRR data unavailable or non-US)
    "hrrr_high_f",
    "hrrr_low_f",
    "hrrr_gfs_diff",
    "hrrr_wind_speed_max_mph",
    # Precip/snow contract type indicators and threshold offset
    "is_precip_contract",
    "is_snow_contract",
    "precip_threshold_offset",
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


_MONTHLY_NORMAL_LOW: dict[str, list[float]] = {
    "NYC": [26, 28, 34, 44, 54, 63, 68, 67, 60, 49, 39, 31],
    "CHI": [16, 20, 30, 40, 50, 60, 66, 65, 56, 44, 33, 21],
    "LAX": [48, 49, 50, 53, 57, 60, 64, 64, 63, 58, 52, 48],
    "DFW": [36, 39, 47, 56, 64, 72, 76, 76, 68, 56, 46, 37],
    "DEN": [16, 18, 25, 33, 43, 52, 59, 57, 47, 35, 23, 16],
    "MIA": [60, 62, 65, 68, 73, 75, 77, 77, 76, 73, 67, 63],
    "PHX": [44, 47, 52, 59, 68, 77, 83, 82, 76, 63, 51, 43],
    "SEA": [36, 36, 38, 41, 47, 52, 56, 56, 52, 45, 39, 35],
    "ATL": [33, 36, 43, 51, 59, 67, 71, 70, 64, 52, 42, 35],
    "BOS": [22, 24, 31, 41, 50, 59, 65, 64, 57, 46, 37, 27],
    "MSP": [5, 10, 23, 36, 48, 58, 63, 61, 51, 38, 24, 10],
    "DTW": [19, 21, 28, 38, 48, 58, 63, 61, 53, 42, 33, 24],
    "STL": [24, 28, 37, 48, 58, 67, 71, 69, 61, 49, 38, 27],
    "SFO": [46, 48, 49, 50, 52, 54, 55, 56, 56, 53, 49, 46],
    "DCA": [28, 31, 38, 47, 57, 66, 71, 70, 63, 51, 41, 32],
}


class WeatherFeatureExtractor:
    """Extract 35 numeric features from a ForecastData for XGBoost.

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
        ensemble: Any | None = None,
        ecmwf: Any | None = None,
        hrrr: Any | None = None,
        is_precip_contract: bool = False,
        is_snow_contract: bool = False,
        precip_threshold_offset: float = 0.0,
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
        features["temp_spread_f"] = (high - low) if high is not None and low is not None else nan
        features["departure_from_norm_f"] = self._departure(
            forecast.city,
            target_date,
            high,
            _MONTHLY_NORMAL_HIGH,
        )
        features["departure_from_norm_low_f"] = self._departure(
            forecast.city,
            target_date,
            low,
            _MONTHLY_NORMAL_LOW,
        )

        # --- Wind features ---
        wind_speed = forecast.wind_speed_max_mph
        wind_gusts = forecast.wind_gusts_max_mph
        features["wind_speed_max_mph"] = _or_nan(wind_speed)
        features["wind_gusts_max_mph"] = _or_nan(wind_gusts)
        wind_dir = forecast.wind_direction_dominant_deg
        if wind_dir is not None:
            rad = math.radians(wind_dir)
            features["wind_direction_sin"] = math.sin(rad)
            features["wind_direction_cos"] = math.cos(rad)
        else:
            features["wind_direction_sin"] = nan
            features["wind_direction_cos"] = nan
        features["wind_gust_ratio"] = (
            (wind_gusts / wind_speed)
            if wind_speed is not None and wind_gusts is not None and wind_speed > 0
            else nan
        )

        # --- Comfort features ---
        app_max = forecast.apparent_temp_max_f
        app_min = forecast.apparent_temp_min_f
        features["apparent_temp_max_f"] = _or_nan(app_max)
        features["apparent_temp_min_f"] = _or_nan(app_min)
        features["apparent_temp_spread_f"] = (
            (app_max - app_min) if app_max is not None and app_min is not None else nan
        )
        # Wind chill delta: actual_low - apparent_low.
        # Positive = wind makes it feel colder (wind chill effect).
        # Negative = humidity makes it feel warmer (heat index effect).
        # Note: meteorological convention uses apparent-actual (opposite sign),
        # but this convention is kept for backward compatibility with trained models.
        features["wind_chill_delta_f"] = (
            (low - app_min) if low is not None and app_min is not None else nan
        )

        # --- Precipitation features ---
        precip_prob_max = forecast.precip_probability_max
        precip_prob_mean = forecast.precip_probability_mean
        features["precip_probability_max"] = _or_nan(precip_prob_max)
        features["precip_probability_mean"] = _or_nan(precip_prob_mean)
        features["precip_prob_spread"] = (
            (precip_prob_max - precip_prob_mean)
            if precip_prob_max is not None and precip_prob_mean is not None
            else nan
        )
        features["precip_sum_in"] = _or_nan(forecast.precip_sum_in)
        features["snowfall_sum_in"] = _or_nan(forecast.snowfall_sum_in)
        features["precip_hours"] = _or_nan(forecast.precip_hours)

        # --- Sunshine / atmosphere ---
        sun_s = forecast.sunshine_duration_s
        features["sunshine_hours"] = sun_s / 3600.0 if sun_s is not None else nan
        daylight_s = forecast.daylight_duration_s
        features["daylight_hours"] = daylight_s / 3600.0 if daylight_s is not None else nan
        features["et0_evapotranspiration_mm"] = _or_nan(
            forecast.et0_evapotranspiration_mm,
        )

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
        features["longitude"] = coords[1] if coords else nan
        features["city_elevation_m"] = _CITY_ELEVATION_M.get(
            forecast.city.upper(),
            nan,
        )

        # --- Bias correction features ---
        if self._bias is not None:
            from sibyl.domains.weather.data.bias_correction import _get_season

            city_biases = self._bias._biases.get(forecast.city.upper(), {})
            season = _get_season(target_date) if target_date else "winter"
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
        days = _days_between(forecast_date, target_date)
        features["days_until_target"] = days
        features["forecast_lead_hours"] = days * 24.0 if not math.isnan(days) else nan
        features["is_low_contract"] = 1.0 if is_low_contract else 0.0

        # --- Threshold offset ---
        features["threshold_offset_f"] = threshold_offset

        # --- Ensemble uncertainty features ---
        if ensemble is not None and getattr(ensemble, "n_members", 0) > 0:
            ens_std = (
                ensemble.temp_high_std
                if not is_low_contract
                else getattr(ensemble, "temp_low_std", None)
            )
            features["ensemble_temp_std"] = _or_nan(ens_std)

            p25 = getattr(ensemble, "temp_high_p25", None)
            p75 = getattr(ensemble, "temp_high_p75", None)
            features["ensemble_temp_iqr"] = (
                (p75 - p25) if p75 is not None and p25 is not None else nan
            )

            # Agreement: do members agree with deterministic forecast direction?
            ens_mean = getattr(ensemble, "temp_high_mean", None)
            features["ensemble_agreement"] = (
                1.0
                if ens_mean is not None and ens_std is not None and ens_std < 2.0
                else 0.0
                if ens_std is not None
                else nan
            )

            features["ensemble_skew"] = _or_nan(getattr(ensemble, "temp_high_skew", None))
            features["ensemble_precip_prob_any"] = _or_nan(
                getattr(ensemble, "precip_frac_nonzero", None)
            )

            # Spread ratio: ensemble std / bias std
            bias_std_val = features.get("bias_std_f", 5.0)
            if ens_std is not None and bias_std_val > 0:
                features["ensemble_spread_ratio"] = ens_std / bias_std_val
            else:
                features["ensemble_spread_ratio"] = nan
        else:
            features["ensemble_temp_std"] = nan
            features["ensemble_temp_iqr"] = nan
            features["ensemble_agreement"] = nan
            features["ensemble_skew"] = nan
            features["ensemble_precip_prob_any"] = nan
            features["ensemble_spread_ratio"] = nan

        # --- ECMWF + NWP consensus features ---
        if ecmwf is not None and getattr(ecmwf, "forecast_high_f", None) is not None:
            ec_high = ecmwf.forecast_high_f
            ec_low = getattr(ecmwf, "forecast_low_f", None)
            features["ecmwf_high_f"] = _or_nan(ec_high)
            features["ecmwf_low_f"] = _or_nan(ec_low)
            features["ecmwf_precip_sum_in"] = _or_nan(
                getattr(ecmwf, "precip_sum_in", None),
            )
            features["ecmwf_wind_speed_max_mph"] = _or_nan(
                getattr(ecmwf, "wind_speed_max_mph", None),
            )
            # Model disagreement — strongest predictor of uncertainty
            gfs_high = features.get("forecast_high_f", nan)
            gfs_low = features.get("forecast_low_f", nan)
            features["ecmwf_gfs_high_diff"] = (
                (ec_high - gfs_high) if ec_high is not None and not math.isnan(gfs_high) else nan
            )
            features["ecmwf_gfs_low_diff"] = (
                (ec_low - gfs_low) if ec_low is not None and not math.isnan(gfs_low) else nan
            )
            # NWP consensus: mean of GFS and ECMWF
            features["nwp_consensus_high_f"] = (
                (gfs_high + ec_high) / 2.0
                if ec_high is not None and not math.isnan(gfs_high)
                else nan
            )
            # Absolute disagreement
            features["nwp_disagreement_f"] = (
                abs(ec_high - gfs_high) if ec_high is not None and not math.isnan(gfs_high) else nan
            )
            # Ensemble vs deterministic: abs(ensemble_mean - deterministic)
            if ensemble is not None:
                ens_mean_val = getattr(ensemble, "temp_high_mean", None)
                if ens_mean_val is not None and not math.isnan(gfs_high):
                    features["nwp_ensemble_vs_deterministic"] = abs(
                        ens_mean_val - gfs_high,
                    )
                else:
                    features["nwp_ensemble_vs_deterministic"] = nan
            else:
                features["nwp_ensemble_vs_deterministic"] = nan
        else:
            features["ecmwf_high_f"] = nan
            features["ecmwf_low_f"] = nan
            features["ecmwf_precip_sum_in"] = nan
            features["ecmwf_wind_speed_max_mph"] = nan
            features["ecmwf_gfs_high_diff"] = nan
            features["ecmwf_gfs_low_diff"] = nan
            features["nwp_consensus_high_f"] = nan
            features["nwp_disagreement_f"] = nan
            features["nwp_ensemble_vs_deterministic"] = nan

        # --- HRRR 3km short-range features ---
        if hrrr is not None and getattr(hrrr, "forecast_high_f", None) is not None:
            hrrr_high = hrrr.forecast_high_f
            hrrr_low = getattr(hrrr, "forecast_low_f", None)
            features["hrrr_high_f"] = _or_nan(hrrr_high)
            features["hrrr_low_f"] = _or_nan(hrrr_low)
            # HRRR-GFS disagreement at different spatial resolutions
            gfs_high = features.get("forecast_high_f", nan)
            features["hrrr_gfs_diff"] = (
                (hrrr_high - gfs_high)
                if hrrr_high is not None and not math.isnan(gfs_high)
                else nan
            )
            features["hrrr_wind_speed_max_mph"] = _or_nan(
                getattr(hrrr, "wind_speed_max_mph", None),
            )
        else:
            features["hrrr_high_f"] = nan
            features["hrrr_low_f"] = nan
            features["hrrr_gfs_diff"] = nan
            features["hrrr_wind_speed_max_mph"] = nan

        # --- Precip/snow contract indicators ---
        features["is_precip_contract"] = 1.0 if is_precip_contract else 0.0
        features["is_snow_contract"] = 1.0 if is_snow_contract else 0.0
        features["precip_threshold_offset"] = precip_threshold_offset

        return features

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _departure(
        city: str,
        target_date: str,
        forecast_temp: float | None,
        normals_table: dict[str, list[float]] | None = None,
    ) -> float:
        """Departure from monthly climatological normal."""
        if forecast_temp is None:
            return float("nan")
        table = normals_table or _MONTHLY_NORMAL_HIGH
        normals = table.get(city.upper())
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
    """Extract (month, day_of_year) from ISO date string.

    Uses a fixed non-leap-year lookup for day_of_year.  In leap years,
    dates after Feb 28 are off by 1 day (e.g., Mar 1 = 60 vs 61).
    This is acceptable for cyclical encoding (sin/cos), where a 1-day
    offset shifts the angle by ~1° out of 360°.
    """
    try:
        parts = date_str.split("-")
        month = int(parts[1])
        day = int(parts[2])
        # Approximate day of year (non-leap)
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

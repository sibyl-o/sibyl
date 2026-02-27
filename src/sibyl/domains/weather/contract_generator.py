"""
Generate paper trading contract IDs for weather temperature contracts.

In paper mode, generates Kalshi-format KXHIGH/KXLOW contract IDs for
upcoming dates across all tracked cities.

Usage:
    from sibyl.domains.weather.contract_generator import generate_paper_contracts

    contracts = generate_paper_contracts(horizon_days=7)
    # ['KXHIGH-26JAN15-CHI-T35', 'KXLOW-26JAN15-CHI-T20', ...]
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from sibyl.domains.weather.data.forecast_service import WeatherForecastService

_MONTH_ABBR = [
    "", "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
    "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
]

# Cities to generate contracts for (excludes SFO — unreliable)
_ACTIVE_CITIES = [
    "NYC", "CHI", "LAX", "DFW", "DEN", "MIA", "PHX", "SEA",
    "ATL", "BOS", "MSP", "DTW", "STL", "DCA",
]

# Seasonal fallback thresholds when no forecast data available
_WINTER_HIGH_THRESHOLDS = [20, 25, 30, 35, 40, 45, 50]
_WINTER_LOW_THRESHOLDS = [10, 15, 20, 25, 30, 35]
_SUMMER_HIGH_THRESHOLDS = [70, 75, 80, 85, 90, 95, 100]
_SUMMER_LOW_THRESHOLDS = [50, 55, 60, 65, 70, 75]


def _is_summer(month: int) -> bool:
    return 4 <= month <= 9


def _format_date(dt: datetime) -> str:
    """Format date as YYMMMDD (e.g., 26JAN15)."""
    yy = dt.year % 100
    mon = _MONTH_ABBR[dt.month]
    return f"{yy:02d}{mon}{dt.day:02d}"


def _make_contract_id(prefix: str, date_str: str, city: str, threshold: int) -> str:
    """Build a contract ID string."""
    return f"{prefix}-{date_str}-{city}-T{threshold}"


def generate_paper_contracts(
    forecast_service: WeatherForecastService | None = None,
    as_of: datetime | None = None,
    horizon_days: int = 7,
    cities: list[str] | None = None,
) -> list[str]:
    """Generate weather contract IDs for paper trading.

    Args:
        forecast_service: Optional forecast cache for threshold generation.
        as_of: Current time (defaults to now UTC).
        horizon_days: Days ahead to generate contracts. Default 7.
        cities: Cities to include. None = all active cities.

    Returns:
        List of contract ID strings (KXHIGH-*, KXLOW-*).
    """
    if as_of is None:
        as_of = datetime.now(UTC)

    target_cities = cities or _ACTIVE_CITIES
    contracts: list[str] = []

    for day_offset in range(horizon_days):
        dt = as_of + timedelta(days=day_offset)
        date_str = _format_date(dt)
        iso_date = dt.strftime("%Y-%m-%d")
        summer = _is_summer(dt.month)

        for city in target_cities:
            # Try forecast-based thresholds first
            fc = None
            if forecast_service is not None:
                fc = forecast_service.get_forecast(city, iso_date)

            if fc is not None and fc.forecast_high_f is not None:
                # Forecast-relative: forecast +/- [-5, 0, +5]
                base_high = round(fc.forecast_high_f)
                high_thresholds = [base_high - 5, base_high, base_high + 5]
            else:
                high_thresholds = (
                    _SUMMER_HIGH_THRESHOLDS if summer else _WINTER_HIGH_THRESHOLDS
                )

            if fc is not None and fc.forecast_low_f is not None:
                base_low = round(fc.forecast_low_f)
                low_thresholds = [base_low - 5, base_low, base_low + 5]
            else:
                low_thresholds = (
                    _SUMMER_LOW_THRESHOLDS if summer else _WINTER_LOW_THRESHOLDS
                )

            for t in high_thresholds:
                contracts.append(_make_contract_id("KXHIGH", date_str, city, t))
            for t in low_thresholds:
                contracts.append(_make_contract_id("KXLOW", date_str, city, t))

    return contracts

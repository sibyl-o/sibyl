"""Weather contract ID parser for Kalshi prediction markets.

Parses Kalshi weather contract IDs into structured metadata:

Daily High:    KXHIGH-{YY}{MON}{DD}-{CITY}-T{TEMP}
Daily Low:     KXLOW-{YY}{MON}{DD}-{CITY}-T{TEMP}
Snowfall:      KXSNOW-{YY}{MON}{DD}-{CITY}-S{INCHES}
Precipitation: KXRAIN-{YY}{MON}{DD}-{CITY}-R{INCHES}

Usage:
    from sibyl.domains.weather.parser import WeatherContractParser

    parser = WeatherContractParser()
    if parser.can_handle("KXHIGH-26JAN15-CHI-T35"):
        meta = parser.parse("KXHIGH-26JAN15-CHI-T35")
        print(meta.contract_type)  # "daily_high"
        print(meta.extra["city"])  # "CHI"
        print(meta.extra["threshold"])  # 35
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# Month abbreviation -> integer mapping.
_MONTH_MAP: dict[str, int] = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}

# Prefixes
_HIGH_PREFIX = "KXHIGH"
_LOW_PREFIX = "KXLOW"
_SNOW_PREFIX = "KXSNOW"
_RAIN_PREFIX = "KXRAIN"
_WIND_PREFIX = "KXWIND"

# ForecastEx prefix — IBKR routes weather contracts as FX-KXHIGH-...
_FX_PREFIX = "FX-"

# Patterns
# KXHIGH-26JAN15-CHI-T35
_HIGH_PATTERN = re.compile(
    r"KXHIGH-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-T(-?[\d]+)$",
    re.IGNORECASE,
)

# KXLOW-26JAN15-NYC-T20
_LOW_PATTERN = re.compile(
    r"KXLOW-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-T(-?[\d]+)$",
    re.IGNORECASE,
)

# KXSNOW-26JAN15-CHI-S6
_SNOW_PATTERN = re.compile(
    r"KXSNOW-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-S([\d.]+)$",
    re.IGNORECASE,
)

# KXRAIN-26JAN15-CHI-R1
_RAIN_PATTERN = re.compile(
    r"KXRAIN-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-R([\d.]+)$",
    re.IGNORECASE,
)

# KXWIND-26JAN15-CHI-W25 (wind speed > 25 mph)
_WIND_PATTERN = re.compile(
    r"KXWIND-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-W([\d]+)$",
    re.IGNORECASE,
)


class WeatherContractParser(ContractParser):
    """Parses Kalshi weather contract IDs into structured metadata.

    Supports daily high, daily low, and snowfall contract types.
    Returns None for unrecognized patterns.
    """

    def can_handle(self, contract_id: str) -> bool:
        """Check if this is a weather contract (Kalshi or ForecastEx)."""
        uid = contract_id.upper()
        # Strip ForecastEx prefix for checking
        if uid.startswith(_FX_PREFIX):
            uid = uid[len(_FX_PREFIX) :]
        return (
            uid.startswith(_HIGH_PREFIX)
            or uid.startswith(_LOW_PREFIX)
            or uid.startswith(_SNOW_PREFIX)
            or uid.startswith(_RAIN_PREFIX)
            or uid.startswith(_WIND_PREFIX)
        )

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse a weather contract ID into metadata.

        Supports both Kalshi (KXHIGH-...) and ForecastEx (FX-KXHIGH-...) formats.
        """
        # Strip ForecastEx prefix before regex matching
        raw_id = contract_id
        ticker = contract_id
        if ticker.upper().startswith(_FX_PREFIX):
            ticker = ticker[len(_FX_PREFIX) :]

        result: ContractMetadata | None = None

        m = _HIGH_PATTERN.match(ticker)
        if m:
            result = self._parse_temp(m, raw_id, "daily_high")
        if result is None:
            m = _LOW_PATTERN.match(ticker)
            if m:
                result = self._parse_temp(m, raw_id, "daily_low")
        if result is None:
            m = _SNOW_PATTERN.match(ticker)
            if m:
                result = self._parse_snow(m, raw_id)
        if result is None:
            m = _RAIN_PATTERN.match(ticker)
            if m:
                result = self._parse_rain(m, raw_id)
        if result is None:
            m = _WIND_PATTERN.match(ticker)
            if m:
                result = self._parse_wind(m, raw_id)

        # Tag ForecastEx exchange if FX- prefix was present
        if result is not None and raw_id.upper().startswith(_FX_PREFIX):
            result.extra["exchange"] = "forecastex"
        return result

    @staticmethod
    def _parse_date(yy: str, mon_str: str, dd: str) -> tuple[int, str]:
        """Extract year and ISO date string from ticker date components."""
        year = 2000 + int(yy)
        month = _MONTH_MAP.get(mon_str.upper(), 1)
        return year, f"{year}-{month:02d}-{int(dd):02d}"

    def _parse_temp(
        self,
        m: re.Match[str],
        raw_id: str,
        contract_type: str,
    ) -> ContractMetadata:
        year, target_date = self._parse_date(
            m.group(1),
            m.group(2),
            m.group(3),
        )
        city = m.group(4).upper()
        threshold = int(m.group(5))

        return ContractMetadata(
            domain="weather",
            contract_type=contract_type,
            raw_id=raw_id,
            extra={
                "city": city,
                "target_date": target_date,
                "threshold": threshold,
                "year": year,
                "game_key": f"{target_date}-{city}-{contract_type}-T{threshold}",
            },
        )

    def _parse_snow(
        self,
        m: re.Match[str],
        raw_id: str,
    ) -> ContractMetadata:
        year, target_date = self._parse_date(
            m.group(1),
            m.group(2),
            m.group(3),
        )
        city = m.group(4).upper()
        threshold = float(m.group(5))

        return ContractMetadata(
            domain="weather",
            contract_type="snowfall",
            raw_id=raw_id,
            extra={
                "city": city,
                "target_date": target_date,
                "threshold": threshold,
                "year": year,
                "game_key": f"{target_date}-{city}-snowfall-S{threshold}",
            },
        )

    def _parse_rain(
        self,
        m: re.Match[str],
        raw_id: str,
    ) -> ContractMetadata:
        year, target_date = self._parse_date(
            m.group(1),
            m.group(2),
            m.group(3),
        )
        city = m.group(4).upper()
        threshold = float(m.group(5))

        return ContractMetadata(
            domain="weather",
            contract_type="precipitation",
            raw_id=raw_id,
            extra={
                "city": city,
                "target_date": target_date,
                "threshold": threshold,
                "year": year,
                "game_key": f"{target_date}-{city}-precipitation-R{threshold}",
            },
        )

    def _parse_wind(
        self,
        m: re.Match[str],
        raw_id: str,
    ) -> ContractMetadata:
        year, target_date = self._parse_date(
            m.group(1),
            m.group(2),
            m.group(3),
        )
        city = m.group(4).upper()
        threshold = int(m.group(5))

        return ContractMetadata(
            domain="weather",
            contract_type="wind_speed",
            raw_id=raw_id,
            extra={
                "city": city,
                "target_date": target_date,
                "threshold": threshold,
                "year": year,
                "game_key": f"{target_date}-{city}-wind_speed-W{threshold}",
            },
        )

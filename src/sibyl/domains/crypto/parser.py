"""
Crypto contract ID parser for Kalshi prediction markets.

Parses Kalshi crypto binary contract IDs in two formats:

1. Numeric date: KXBTC-{YYMMDD}-{DIRECTION}{STRIKE}
                 e.g., KXBTC-260215-T95000 (BTC > $95,000 on Feb 15 2026)

2. Alpha date:   KXBTC-{YY}{MON}{DD}{HH}-{DIRECTION}{STRIKE}
                 e.g., KXBTC-26FEB2017-B69000 (BTC < $69,000 on Feb 20 2026 5PM ET)

Direction codes:
    T = above (over threshold)
    B = below (under threshold)

Usage:
    from sibyl.domains.crypto.parser import CryptoContractParser

    parser = CryptoContractParser()
    if parser.can_handle("KXBTC-26FEB2017-B69000"):
        meta = parser.parse("KXBTC-26FEB2017-B69000")
        print(meta.contract_type)  # "price_below"
        print(meta.extra["asset"])  # "BTC"
"""

from __future__ import annotations

import re

from sibyl.domains.base import ContractMetadata, ContractParser

# SOL/AVAX added 2026-05-09 per ADR-004 multi-domain fan-out — the
# OHLCV fetcher and daily ingest already pull these assets, but
# Kalshi contracts under those tickers were silently rejected at
# routing until this regex update.
CRYPTO_PREFIXES = ("KXBTC", "KXETH", "KXSOL", "KXAVAX")

# Format 1: KXBTC-YYMMDD-T95000 (numeric date)
# Also matches KXBTCD (daily BTC) variant
_NUMERIC_PATTERN = re.compile(
    r"KX(BTCD?|ETH|SOL|AVAX)-(\d{6})-([TB])(\d+(?:\.\d+)?)$", re.IGNORECASE
)

# Format 2: KXBTC-26FEB2017-B69000 (alpha month + hour)
# Also matches KXBTCD (daily BTC) variant
_ALPHA_PATTERN = re.compile(
    r"KX(BTCD?|ETH|SOL|AVAX)-(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)"
    r"(\d{2})(\d{2})-([TB])(\d+(?:\.\d+)?)$",
    re.IGNORECASE,
)

_MONTH_MAP = {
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

# Generic fallback for other crypto series
_GENERIC_PATTERN = re.compile(r"KX(BTCD?|ETH|SOL|AVAX)-(.+)$", re.IGNORECASE)


class CryptoContractParser(ContractParser):
    """Parses Kalshi crypto contract IDs into structured metadata."""

    def can_handle(self, contract_id: str) -> bool:
        upper = contract_id.upper()
        return any(upper.startswith(prefix) for prefix in CRYPTO_PREFIXES)

    @staticmethod
    def _normalize_asset(raw: str) -> str:
        """Normalize asset code: BTCD → BTC (daily variant)."""
        asset = raw.upper()
        if asset == "BTCD":
            return "BTC"
        return asset

    def parse(self, contract_id: str) -> ContractMetadata | None:
        # Try numeric format: KXBTC-YYMMDD-T95000
        m = _NUMERIC_PATTERN.match(contract_id)
        if m:
            asset = self._normalize_asset(m.group(1))
            date_str = m.group(2)  # YYMMDD
            direction = m.group(3).upper()
            strike = float(m.group(4))

            year = 2000 + int(date_str[:2])
            month = int(date_str[2:4])
            day = int(date_str[4:6])

            return self._make_metadata(
                contract_id,
                asset,
                year,
                month,
                day,
                direction,
                strike,
            )

        # Try alpha format: KXBTC-26FEB2017-B69000
        m = _ALPHA_PATTERN.match(contract_id)
        if m:
            asset = self._normalize_asset(m.group(1))
            yy = int(m.group(2))
            month_str = m.group(3).upper()
            day = int(m.group(4))
            hour_et = int(m.group(5))  # Hour in ET (e.g. 17 = 5PM ET)
            direction = m.group(6).upper()
            strike = float(m.group(7))

            year = 2000 + yy
            month = _MONTH_MAP[month_str]

            return self._make_metadata(
                contract_id,
                asset,
                year,
                month,
                day,
                direction,
                strike,
                hour_et=hour_et,
            )

        # Fallback: any KXBTC/KXETH contract
        m = _GENERIC_PATTERN.match(contract_id)
        if m:
            asset = m.group(1).upper()
            suffix = m.group(2)
            return ContractMetadata(
                domain="crypto",
                contract_type="generic",
                raw_id=contract_id,
                extra={
                    "asset": asset,
                    "suffix": suffix,
                    "cache_key": f"crypto:{contract_id}",
                },
            )

        return None

    @staticmethod
    def _make_metadata(
        contract_id: str,
        asset: str,
        year: int,
        month: int,
        day: int,
        direction: str,
        strike: float,
        *,
        hour_et: int | None = None,
    ) -> ContractMetadata:
        """Build ContractMetadata from parsed price-threshold fields.

        Args:
            hour_et: Hour component from alpha-format contracts (ET timezone).
                Kalshi crypto contracts use ET hours (e.g. 17 = 5PM ET = 22:00 UTC).
                When provided, ``expiry_hour_utc`` is set in the extra dict.
                When absent, defaults to end-of-day 23:59 UTC.
        """
        contract_type = "price_above" if direction == "T" else "price_below"
        # Use int strike when possible (no decimal part)
        strike_val: int | float = int(strike) if strike == int(strike) else strike
        # Convert ET hour to UTC using DST-aware ZoneInfo.
        # Kalshi ET respects DST: EST=UTC-5 (winter), EDT=UTC-4 (summer).
        expiry_hour_utc = 23
        expiry_minute_utc = 59
        if hour_et is not None:
            try:
                from zoneinfo import ZoneInfo

                et_tz = ZoneInfo("America/New_York")
                # Build a datetime in ET, extract the UTC offset
                from datetime import datetime as _dt

                probe = _dt(year, month, day, hour_et, tzinfo=et_tz)
                utc_offset_h = int(probe.utcoffset().total_seconds() // 3600)  # type: ignore[union-attr]
                expiry_hour_utc = (hour_et - utc_offset_h) % 24
                expiry_minute_utc = 0
            except Exception:
                # Fallback: assume EST (UTC-5) if ZoneInfo unavailable
                expiry_hour_utc = (hour_et + 5) % 24
                expiry_minute_utc = 0
        return ContractMetadata(
            domain="crypto",
            contract_type=contract_type,
            raw_id=contract_id,
            extra={
                "asset": asset,
                "strike": strike_val,
                "expiry_year": year,
                "expiry_month": month,
                "expiry_day": day,
                "expiry_hour_utc": expiry_hour_utc,
                "expiry_minute_utc": expiry_minute_utc,
                "direction": "above" if direction == "T" else "below",
                "cache_key": f"crypto:{asset}:{year}{month:02d}{day:02d}:{direction}{strike_val}",
            },
        )

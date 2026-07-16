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
        # Authoritative bracket geometry, if this contract was seen by a live
        # scan (production LiveTrader path — the registry reaches us via the
        # string-only parse(), with no market dict in scope). Empty cache (CI/
        # tests, non-scanned contracts) → fall through to the string heuristic,
        # so existing behavior is byte-identical when no scan has run.
        from sibyl.domains.crypto.bracket_scan import get_scanned_market

        scanned = get_scanned_market(contract_id)
        if scanned is not None:
            meta = self.parse_from_market(scanned)
            if meta is not None:
                return meta

        return self._parse_string(contract_id)

    def _parse_string(self, contract_id: str) -> ContractMetadata | None:
        """String-only parse (does NOT consult the scanned-market cache).

        The original ticker-regex heuristic. ``parse_from_market`` uses THIS for
        the base asset/expiry rather than ``parse`` — otherwise a cached contract
        would recurse parse → parse_from_market → parse forever.
        """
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

    def parse_from_market(self, market: dict) -> ContractMetadata | None:
        """Authoritative bracket-aware parse using a live Kalshi market object.

        Kalshi crypto markets are scalar-bracket: each event is split into one
        ``less`` bottom tail, many ``between`` brackets ``[floor, cap]``, and one
        ``greater`` top tail. The ticker string alone CANNOT encode a bracket's
        bounds — band width varies across events — so the string-only ``parse()``
        mislabels every ``between`` bracket as ``price_below`` (the root of the
        crypto bracket mis-spec). This path overlays the AUTHORITATIVE
        ``strike_type``/``floor_strike``/``cap_strike`` from a scanned market
        object onto the string-parsed asset/expiry, yielding the correct type:

            greater -> price_above   (settles YES iff S >= floor_strike)  [tail]
            less    -> price_below   (settles YES iff S <= cap_strike)    [tail]
            between -> price_between (settles YES iff floor <= S <= cap)   [band]

        Direction vocabulary stays ``above``/``below`` for tails (so the existing
        2-state matcher/settler keep working byte-identically); ``between`` is a
        distinct value that only bracket-aware code reads. Falls back to the
        string ``parse()`` heuristic when ``strike_type`` is absent (offline/CI).
        """
        ticker = market.get("ticker") or market.get("contract_id") or ""
        base = self._parse_string(ticker)  # string-only — avoids cache recursion
        if base is None:
            return None
        strike_type = market.get("strike_type")
        if not strike_type:
            return base  # no authoritative geometry — string heuristic stands

        floor = market.get("floor_strike")
        cap = market.get("cap_strike")
        extra = dict(base.extra)
        extra["strike_type"] = strike_type
        extra["floor"] = floor
        extra["cap"] = cap

        if strike_type == "greater":
            contract_type = "price_above"
            extra["direction"] = "above"
            if floor is not None:
                extra["strike"] = int(floor) if float(floor).is_integer() else float(floor)
        elif strike_type == "less":
            contract_type = "price_below"
            extra["direction"] = "below"
            if cap is not None:
                extra["strike"] = int(cap) if float(cap).is_integer() else float(cap)
        elif strike_type == "between":
            contract_type = "price_between"
            extra["direction"] = "between"
            # extra['strike'] left as the ticker-label (~band midpoint) for legacy
            # single-strike readers; PR5's model path uses floor/cap directly.
        else:
            # 'custom' or unknown — keep the string-parsed type, but record the
            # authoritative strike_type so callers can route/skip it knowingly.
            return ContractMetadata(
                domain=base.domain,
                contract_type=base.contract_type,
                raw_id=ticker,
                extra=extra,
            )

        return ContractMetadata(
            domain="crypto",
            contract_type=contract_type,
            raw_id=ticker,
            extra=extra,
        )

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
        # Convert the FULL ET expiry instant to UTC (DST-aware; EST=UTC-5, EDT=UTC-4).
        # The conversion must carry the DATE, not just wrap the hour: an ET-evening
        # event (hour_et >= 20 EDT / >= 19 EST) settles on the NEXT UTC day. The old
        # `(hour_et - offset) % 24` wrapped the hour while keeping the ET date, so
        # e.g. KXETH-26JUL1420 (Jul 14 20:00 ET = Jul 15 00:00 UTC) stamped
        # "Jul 14 00:00 UTC" — 24h EARLY, making every evening event look expired
        # all day (tte=0 → degenerate 0.5 partitions, intrinsic-branch betweens,
        # zeroed tte features). Same bug class as the MLB parser ET fix (#1343).
        expiry_year, expiry_month, expiry_day = year, month, day
        expiry_hour_utc = 23
        expiry_minute_utc = 59
        if hour_et is not None:
            from datetime import UTC as _utc
            from datetime import datetime as _dt
            from datetime import timedelta as _td

            try:
                from zoneinfo import ZoneInfo

                et_tz = ZoneInfo("America/New_York")
                expiry_utc = _dt(year, month, day, hour_et, tzinfo=et_tz).astimezone(_utc)
            except Exception:
                # Fallback: assume EST (UTC-5) if ZoneInfo unavailable — still via a
                # real datetime shift so the day carries.
                expiry_utc = _dt(year, month, day, hour_et, tzinfo=_utc) + _td(hours=5)
            expiry_year, expiry_month, expiry_day = (
                expiry_utc.year,
                expiry_utc.month,
                expiry_utc.day,
            )
            expiry_hour_utc = expiry_utc.hour
            expiry_minute_utc = 0
        return ContractMetadata(
            domain="crypto",
            contract_type=contract_type,
            raw_id=contract_id,
            extra={
                "asset": asset,
                "strike": strike_val,
                "expiry_year": expiry_year,
                "expiry_month": expiry_month,
                "expiry_day": expiry_day,
                "expiry_hour_utc": expiry_hour_utc,
                "expiry_minute_utc": expiry_minute_utc,
                "direction": "above" if direction == "T" else "below",
                "cache_key": f"crypto:{asset}:{year}{month:02d}{day:02d}:{direction}{strike_val}",
            },
        )

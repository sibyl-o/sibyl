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

import math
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
# Two Kalshi formats coexist for temperature contracts:
#
#   Legacy:    KXHIGH-26JAN15-CHI-T35           (city as standalone segment)
#   Compact:   KXHIGHNY-26MAY10-T79             (city merged into prefix)
#              KXHIGHDEN-26MAY09-B72.5          (city merged, decimal allowed)
#
# THE LETTER DOES NOT ENCODE DIRECTION. Read from Kalshi's own `rules_primary`
# on 2026-09-18, for every one of KXHIGHCHI/DEN/LAX/MIA:
#
#   KXHIGHCHI-26SEP18-T77    strike_type=greater  floor=77  "greater than 77 degrees"
#   KXHIGHCHI-26SEP18-T70    strike_type=less     cap=70    "less than 70 degrees"
#   KXHIGHCHI-26SEP18-B76.5  strike_type=between  [76,77]   "between 76-77 degrees"
#
# So `T` is BOTH directions depending on where it sits in the event's ladder (the
# lowest T is the bottom tail, the highest is the top tail), and `B` is an INTERVAL
# [floor, floor+1] -- not "below". Scoring `B76.5` as "below 76.5" asks a different
# question than the one the contract settles.
#
# Measured consequence, 1,219 settled contracts carrying both a captured venue
# determination and the true observed scalar: the ticker-letter reading agreed with
# Kalshi 47.9% of the time; the geometry above agreed 85.3%, and 99.3% once the
# observation is more than 2F from a flip point (the remainder is a separate defect
# -- we read NWS, Kalshi settles on The Weather Company at a named station).
#
# `parse()` therefore CANNOT return trustworthy geometry. Use `parse_from_market()`.
#
# Both forms must parse — the live Kalshi market scanner (sampled
# 2026-05-10 via paper-weather journal) emits the compact form
# exclusively, and the original parser silently failed on it because
# ``can_handle`` matched by prefix substring (``KXHIGHNY`` starts with
# ``KXHIGH``) while ``parse`` rejected the regex shape — leaving the
# weather flywheel starved despite an active paper trader. Adding the
# compact pattern unstarves it; tightening ``can_handle`` to actually
# validate prevents future log-spam on unrecognized shapes.

# Legacy: KXHIGH-26JAN15-CHI-T35
_HIGH_PATTERN = re.compile(
    r"KXHIGH-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-T(-?[\d]+)$",
    re.IGNORECASE,
)
# Compact: KXHIGHNY-26MAY10-T79 or KXHIGHDEN-26MAY09-B72.5
_HIGH_COMPACT_PATTERN = re.compile(
    r"KXHIGH([A-Z]{2,5})-(\d{2})([A-Z]{3})(\d{2})-([TB])(-?[\d]+(?:\.\d+)?)$",
    re.IGNORECASE,
)

# Legacy: KXLOW-26JAN15-NYC-T20
_LOW_PATTERN = re.compile(
    r"KXLOW-(\d{2})([A-Z]{3})(\d{2})-([A-Z]{2,5})-T(-?[\d]+)$",
    re.IGNORECASE,
)
# Compact: KXLOWNY-26MAY10-T45 or KXLOWDEN-26MAY09-B38.5
_LOW_COMPACT_PATTERN = re.compile(
    r"KXLOW([A-Z]{2,5})-(\d{2})([A-Z]{3})(\d{2})-([TB])(-?[\d]+(?:\.\d+)?)$",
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


def resolve_from_geometry(
    strike_type: str | None,
    floor_strike: float | None,
    cap_strike: float | None,
    observed: float | None,
) -> bool | None:
    """Does this contract settle YES, given the venue's geometry and an observation?

    ``None`` means UNDECIDABLE -- a missing or non-finite observation, an absent or
    unrecognised ``strike_type``, a strike the venue did not supply or one that is not
    finite, or a reversed interval. It is never coerced to False:
    "we could not decide" and "it settled NO" are different facts, and collapsing them is
    how a scoring population silently fills with fabricated verdicts.

    The comparisons are the venue's own words, from `rules_primary` (2026-09-18):

        greater  "is greater than {floor} degrees"     -> observed >  floor   (STRICT)
        less     "is less than {cap} degrees"          -> observed <  cap     (STRICT)
        between  "is between {floor}-{cap} degrees"    -> floor <= observed <= cap

    The strictness is not a guess. Scoring 1,219 settled weather contracts that carry both
    a captured venue determination and the true observed scalar, these rules reproduce
    Kalshi's own verdict 85.3% of the time overall and **99.3%** once the observation sits
    more than 2F from a flip point. The residual is a SOURCE defect, not a geometry one:
    we read NWS while Kalshi settles on The Weather Company at a named station (CLIMDW,
    CLIDEN, CLILAX, CLIMIA), and a 1-2F disagreement only changes the answer near an edge
    -- which is exactly where the residual sits, and why 1F-wide `between` contracts err
    at 17.6% while open-ended tails err at 4.9%.

    That residual is NOT fixed here, and this function must not be read as making
    settlement correct on its own.
    """
    if observed is None or strike_type is None:
        return None
    # NaN and the infinities are NOT observations. Without this, IEEE comparison
    # semantics hand back a confident verdict from invalid evidence: every NaN
    # comparison is False, so `observed > floor` returns False and a NaN reads as a
    # settled NO; `+inf > floor` returns True and reads as a settled YES. Both are
    # fabricated verdicts, which is the failure class this function's contract forbids.
    if not math.isfinite(observed):
        return None

    st = str(strike_type).strip().lower()
    if st == "greater":
        if floor_strike is None or not math.isfinite(floor_strike):
            return None
        return bool(observed > floor_strike)
    if st == "less":
        if cap_strike is None or not math.isfinite(cap_strike):
            return None
        return bool(observed < cap_strike)
    if st == "between":
        if floor_strike is None or cap_strike is None:
            return None
        if not (math.isfinite(floor_strike) and math.isfinite(cap_strike)):
            return None
        # A reversed interval is not an empty one. `77 <= x <= 76` is unsatisfiable, so
        # every observation would read as a settled NO — a definite answer derived from
        # a bound the venue could not have sent. Malformed geometry is undecidable.
        if floor_strike > cap_strike:
            return None
        return bool(floor_strike <= observed <= cap_strike)
    return None


class WeatherContractParser(ContractParser):
    """Parses Kalshi weather contract IDs into structured metadata.

    Supports daily high, daily low, and snowfall contract types.
    Returns None for unrecognized patterns.
    """

    def can_handle(self, contract_id: str) -> bool:
        """True iff ``parse`` would return a non-None result.

        Prior to 2026-05-10 this was a cheap prefix check, which produced
        false positives on the compact Kalshi form (``KXHIGHNY-...``
        starts with ``KXHIGH``) and triggered a registry warning every
        time the paper-weather poll cycle saw a contract this parser
        claimed to own but couldn't parse. Defer to ``parse`` so the
        two are guaranteed consistent — the regex cost is dominated by
        the network poll anyway.
        """
        return self.parse(contract_id) is not None

    def parse(self, contract_id: str) -> ContractMetadata | None:
        """Parse a weather contract ID into metadata from the TICKER STRING ALONE.

        The returned ``extra["direction"]`` is a HEURISTIC and is wrong for most
        contracts -- see the module header. It is retained because the city, date and
        contract-type fields are correct and widely used, and because offline/CI callers
        have no market dict. Callers that need the settlement geometry must use
        :meth:`parse_from_market`, and callers that receive this object can tell the
        difference: ``extra["geometry_source"]`` is ``"ticker_heuristic"`` here and
        ``"venue"`` there.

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
            m = _HIGH_COMPACT_PATTERN.match(ticker)
            if m:
                result = self._parse_temp_compact(m, raw_id, "daily_high")
        if result is None:
            m = _LOW_PATTERN.match(ticker)
            if m:
                result = self._parse_temp(m, raw_id, "daily_low")
        if result is None:
            m = _LOW_COMPACT_PATTERN.match(ticker)
            if m:
                result = self._parse_temp_compact(m, raw_id, "daily_low")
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
        if result is not None:
            # Stamped on EVERY string parse so a consumer can refuse it. The crypto
            # parser has the same fallback and does NOT mark it, which is filed as
            # #2283: a caller cannot tell venue geometry from a guess.
            result.extra.setdefault("geometry_source", "ticker_heuristic")
        return result

    def parse_from_market(self, market: dict) -> ContractMetadata | None:
        """Parse with the geometry taken from the VENUE, never from the ticker letter.

        ``market`` is a Kalshi market dict as returned by the markets endpoint and held
        in the scan cache. The fields that matter are ``strike_type`` (``greater`` /
        ``less`` / ``between``), ``floor_strike`` and ``cap_strike`` -- the same three
        the crypto parser already reads, and the same three that are populated on every
        crypto ledger row and NULL on every weather one.

        When ``strike_type`` is absent the string parse is returned unchanged and still
        marked ``geometry_source="ticker_heuristic"``, so an absent geometry is
        reportable rather than silently indistinguishable from a venue-sourced one.
        """
        ticker = market.get("ticker") or market.get("contract_id") or ""
        base = self.parse(ticker)
        if base is None:
            return None

        strike_type = market.get("strike_type")
        if not strike_type:
            return base  # already marked ticker_heuristic by parse()

        extra = dict(base.extra)
        extra["geometry_source"] = "venue"
        extra["strike_type"] = strike_type
        extra["floor_strike"] = market.get("floor_strike")
        extra["cap_strike"] = market.get("cap_strike")

        # `direction` is LEFT EXACTLY AS THE STRING PARSE SET IT ("T"/"B"), on purpose.
        #
        # It is tempting to overwrite it with the venue's sense ("above"/"below"/
        # "between"), and the first version of this function did. That silently inverts
        # two live consumers, because both branch on the LETTER and both default to the
        # at-or-above arm when they do not recognise the value:
        #
        #   monitoring/weather_crps.py:256  direction = str(leg.get("direction") or "T").upper()
        #   monitoring/weather_crps.py:258  if direction == "B":
        #   cli/factory.py:5698, 5706       if direction == "T"
        #   cli/factory.py:5805             str(extra.get("direction", "T")).upper()
        #
        # `"below".upper()` is `"BELOW"`, which is neither `"T"` nor `"B"`, so a
        # "less than 70 degrees" contract would be scored as "at or above 70" — a 95F
        # forecast reading ~99% YES on a contract that settles NO. Changing the value
        # space of a field other code branches on is a worse defect than the one this
        # function exists to fix, and it would have shipped inert and fired later.
        #
        # The venue's geometry is therefore published under its OWN keys. A consumer
        # that wants the truth reads `strike_type`/`floor_strike`/`cap_strike`, or asks
        # `geometry_source == "venue"`; `direction` keeps meaning exactly what it has
        # always meant, which is "the letter in the ticker".
        extra["venue_direction"] = {
            "greater": "above",
            "less": "below",
            "between": "between",
        }.get(strike_type, "unknown")
        return ContractMetadata(
            domain=base.domain,
            contract_type=base.contract_type,
            raw_id=base.raw_id,
            extra=extra,
        )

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

    def _parse_temp_compact(
        self,
        m: re.Match[str],
        raw_id: str,
        contract_type: str,
    ) -> ContractMetadata:
        """Compact form: ``KX{HIGH|LOW}{CITY}-{YY}{MON}{DD}-{T|B}{THRESH}``.

        Groups: 1=city, 2=yy, 3=mon_str, 4=dd, 5=direction (T|B), 6=threshold.
        Threshold may be decimal in the ``B`` (below) variant; coerce to
        float and preserve as int when the value is exactly integral so
        downstream consumers that expect ``int`` for the legacy form still
        work. ``direction`` ('T'==at-or-above, 'B'==below) is preserved in
        ``extra`` so the threshold-arb / harvester strategies can branch.
        """
        city = m.group(1).upper()
        year, target_date = self._parse_date(
            m.group(2),
            m.group(3),
            m.group(4),
        )
        direction = m.group(5).upper()
        threshold_raw = float(m.group(6))
        threshold: float | int = (
            int(threshold_raw) if threshold_raw == int(threshold_raw) else threshold_raw
        )

        return ContractMetadata(
            domain="weather",
            contract_type=contract_type,
            raw_id=raw_id,
            extra={
                "city": city,
                "target_date": target_date,
                "threshold": threshold,
                "direction": direction,
                "year": year,
                "game_key": f"{target_date}-{city}-{contract_type}-{direction}{threshold}",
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

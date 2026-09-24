"""
Crypto contract ID parser for Kalshi prediction markets.

Parses Kalshi crypto binary contract IDs in two ticker forms:

1. Numeric date: KXBTC-{YYMMDD}-{LETTER}{LABEL}
                 e.g., KXBTC-260215-T95000

2. Alpha date:   KXBTC-{YY}{MON}{DD}{HH}-{LETTER}{LABEL}
                 e.g., KXBTC-26FEB2017-B69000

THE LETTER IS A LABEL, NOT A GEOMETRY (#2283)
---------------------------------------------
``T``/``B`` name the rung; they do NOT say which side of it settles YES. Read
live from Kalshi's public ``markets`` endpoint on 2026-09-16, same event, same
prefix letter, opposite directions::

    KXBTC-26SEP1717-T85249.99   strike_type = "greater"
    KXBTC-26SEP1717-T65750      strike_type = "less"

and a third form the letter cannot express at all — a two-sided band::

    KXBTC-26AUG2909-B69750      strike_type = "between"  floor_strike = 69700

So ``T -> price_above`` / ``B -> price_below`` is a fabrication. It was armed in
production: it decided which side of the strike a crypto position was betting
on, and the cohort settler read the same guessed ``direction`` to decide whether
the contract had settled YES. This module therefore refuses rather than guesses:

* :meth:`CryptoContractParser.parse` returns metadata ONLY when the venue's own
  ``strike_type`` for that contract is in the scanned-market cache; otherwise
  ``None``.
* :meth:`CryptoContractParser.parse_from_market` returns metadata ONLY when the
  market object carries a ``strike_type`` this module knows how to map;
  otherwise ``None``.
* :meth:`CryptoContractParser.parse_expiry_fields` exposes the ticker-string
  facts that ARE in the string (asset, expiry instant, strike label) as a plain
  dict, with no ``direction`` key and no ``contract_type`` — deliberately not a
  ``ContractMetadata``, so handing it to a model or a ledger writer in place of
  a verified parse raises ``AttributeError`` instead of pricing. That makes the
  mistake loud; it does not make it impossible.

  Note the one gap: a ``_GENERIC_PATTERN`` ticker (``KXBTC-WEEKLY-…``) has no
  expiry in its string at all, so this returns a dict WITHOUT the expiry keys.
  Callers that need the instant must check, as ``_make_crypto_settler`` does.

``None`` is the refusal because it is the one callers cannot coerce: there is no
``extra`` dict to ``.get("direction", "above")`` from.

WHICH CALLERS WERE CHECKED, AND HOW FAR THAT GOES
-------------------------------------------------
Every ``parse`` call site under ``src/`` and ``scripts/`` was read on
2026-09-20 and each skips on ``None`` — the ledger bracket-field stamper, both
``live_trader`` sites, the autopilot secondary, the settler, and the paper/scan
scripts (``rg 'parser\\.parse\\(|_PARSER\\.parse\\('`` reproduces the list).
``DomainRegistry.parse_contract`` loops over parsers and returns the first
non-``None``, so a refusal there could in principle let another domain's parser
claim the contract. It cannot: no other registered parser's ``can_handle``
accepts a ``KX{BTC,ETH,…}-`` ticker, so the loop falls through and the registry
returns ``None`` (and logs "claimed can_handle but parse returned None"). Pinned
by ``test_no_other_domain_claims_a_refused_crypto_contract``, which registers the
whole plugin set rather than crypto alone — a crypto-only registry cannot fail
this way and so cannot test it.

That claim stopped at ``src/`` and ``scripts/`` in an earlier revision, and it
should not have: ``tests/integration/test_crypto_money_path.py`` held ten
un-guarded call sites, one of which still asserted ``direction == "above"``
from the ticker letter — the integration twin of the unit tests this change
deletes. CI caught it; the essay did not. Both integration files now publish
venue geometry through a fixture.

A metadata object carrying an "unverified" marker would instead have been read
as a real forecast by ``CryptoPredictionModel``: its ML path inverts only for
``contract_type == "price_below"`` and so returns P(S>K) for anything else, and
its Black-Scholes baseline falls to a flat 0.5 — the refusal-laundered-into-a-
number failure this repo has already paid for.

Usage:
    from sibyl.domains.crypto.parser import CryptoContractParser

    parser = CryptoContractParser()
    meta = parser.parse_from_market(
        {"ticker": "KXBTC-26AUG2909-B69750", "strike_type": "between",
         "floor_strike": 69700, "cap_strike": 69749.99}
    )
    print(meta.contract_type)   # "price_between"
    print(meta.extra["asset"])  # "BTC"
"""

from __future__ import annotations

import logging
import re

from sibyl.domains.base import ContractMetadata, ContractParser

logger = logging.getLogger(__name__)

#: ``contract_type`` for the internal, string-only parse. It is deliberately not
#: one of the ``price_*`` values any model or scorer branches on: the string has
#: not told us which side settles YES, so no directional type may be claimed.
#: Only :meth:`CryptoContractParser.parse_from_market` may overwrite it, and only
#: from the venue's own ``strike_type``.
UNVERIFIED_GEOMETRY = "crypto_geometry_unverified"

#: The ``strike_type`` values this module knows how to turn into a direction.
#: Anything else (``"custom"``, or a value Kalshi adds later) is refused rather
#: than mapped by guess.
SUPPORTED_STRIKE_TYPES = ("greater", "less", "between")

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
        """Bracket-aware metadata for a crypto ticker, or ``None`` (fail closed).

        The only source of a contract's direction is the venue's own
        ``strike_type``, which reaches this string-only entry point through the
        scanned-market cache (``bracket_scan``). A contract the live scan has not
        published is REFUSED: see the module docstring for the two live tickers
        that share a ``T`` prefix and settle in opposite directions.

        Callers that only need the ticker-string facts (asset, expiry instant)
        and make no claim about direction use :meth:`parse_expiry_fields`.
        """
        from sibyl.domains.crypto.bracket_scan import get_scanned_market

        scanned = get_scanned_market(contract_id)
        if scanned is not None:
            meta = self.parse_from_market(scanned)
            if meta is not None:
                return meta

        if self.can_handle(contract_id):
            # Loud, not silent: the contract IS ours and we are declining to
            # price it. `DomainRegistry.parse_contract` logs its own warning on
            # top of this for the routing path; the direct callers
            # (cohort daemon, cohort settler, bracket-field stamper) have no
            # such log of their own.
            logger.warning(
                "crypto parse refused for %s: no venue strike_type in the scan "
                "cache — the ticker letter does not encode direction (#2283)",
                contract_id,
            )
        return None

    def _parse_string(self, contract_id: str) -> ContractMetadata | None:
        """String-only parse of the ticker's LABELS — never its geometry.

        Returns ``contract_type=UNVERIFIED_GEOMETRY`` and an ``extra`` with no
        ``direction`` key, because the ticker string does not carry one.
        ``parse_from_market`` uses THIS for the base asset/expiry rather than
        ``parse`` — otherwise a cached contract would recurse
        parse → parse_from_market → parse forever.
        """
        # Try numeric format: KXBTC-YYMMDD-T95000
        m = _NUMERIC_PATTERN.match(contract_id)
        if m:
            asset = self._normalize_asset(m.group(1))
            date_str = m.group(2)  # YYMMDD
            letter = m.group(3).upper()  # rung LABEL (T/B), not a direction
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
                letter,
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
            letter = m.group(6).upper()  # rung LABEL (T/B), not a direction
            strike = float(m.group(7))

            year = 2000 + yy
            month = _MONTH_MAP[month_str]

            return self._make_metadata(
                contract_id,
                asset,
                year,
                month,
                day,
                letter,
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

    def parse_expiry_fields(self, contract_id: str) -> dict | None:
        """Ticker-string facts only — asset, expiry instant, strike LABEL.

        For callers that need the expiry (a horizon bucket, a settled-yet check)
        and assert nothing about which side settles YES. Returns a plain ``dict``,
        not a ``ContractMetadata``, precisely so it cannot be passed to a model,
        a ledger writer or anything else that expects a parsed contract: those
        take a ``ContractMetadata`` and would raise on a dict rather than read a
        geometry that was never verified.

        The dict never contains ``direction`` or ``contract_type``. ``strike`` is
        the number printed in the ticker — a rung LABEL. It is NOT a threshold
        with a known side, and for a ``between`` bracket it is not even a bound.

        ``None`` when the ticker is not a crypto ticker this module recognizes.
        """
        base = self._parse_string(contract_id)
        if base is None:
            return None
        return dict(base.extra)

    def parse_from_market(self, market: dict) -> ContractMetadata | None:
        """Authoritative bracket-aware parse using a live Kalshi market object.

        Kalshi crypto markets are scalar-bracket: each event is split into one
        ``less`` bottom tail, many ``between`` brackets ``[floor, cap]``, and one
        ``greater`` top tail. The ticker string encodes neither the bracket's
        bounds nor its direction (module docstring, #2283), so this is the ONLY
        path that may assign a directional ``contract_type``. It overlays the
        AUTHORITATIVE ``strike_type``/``floor_strike``/``cap_strike`` from a
        scanned market object onto the string-parsed asset/expiry:

            greater -> price_above   (settles YES iff S >  floor_strike)  [tail]
            less    -> price_below   (settles YES iff S <  cap_strike)    [tail]
            between -> price_between (settles YES iff floor <= S <= cap)   [band]

        The tails are STRICT and the band is INCLUSIVE, and the tail shares
        its bound with the neighbouring band (``KXBTC-26SEP2115-T70700`` has
        ``cap_strike`` 70700 and ``KXBTC-26SEP2115-B70750`` has
        ``floor_strike`` 70700), so the shared point pays the band: the venue
        reads the tail as "is below 70700" / "$70,699.99 or below", the band
        as "between 70700-70799.99", the top tail ``T89299.99`` as "is above
        89299.99" / "$89,300 or above", and the strike_type vocabulary carries
        separate ``less_or_equal`` / ``greater_or_equal`` members (verified
        2026-09-21; see `execution/price_feed.py` for the settled record).

        Direction vocabulary stays ``above``/``below`` for tails, so the existing
        2-state matcher/settler keep working; ``between`` is a distinct value that
        only bracket-aware code reads.

        Returns ``None`` — fail closed — when the market object carries no
        ``strike_type``, or one outside :data:`SUPPORTED_STRIKE_TYPES`.
        """
        ticker = market.get("ticker") or market.get("contract_id") or ""
        base = self._parse_string(ticker)  # string-only — avoids cache recursion
        if base is None:
            return None
        strike_type = market.get("strike_type")
        if strike_type not in SUPPORTED_STRIKE_TYPES:
            # No venue geometry (or one we have never mapped) → refuse. Standing
            # on the ticker letter here is what #2283 is: the letter labels the
            # rung, it does not say which side of it settles YES.
            logger.warning(
                "crypto parse_from_market refused for %s: strike_type=%r is not one of %s (#2283)",
                ticker or "<no ticker>",
                strike_type,
                SUPPORTED_STRIKE_TYPES,
            )
            return None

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
            # single-strike readers; the model path uses floor/cap directly.
        else:
            # Unreachable while SUPPORTED_STRIKE_TYPES has exactly these three
            # members, and spelled out rather than left as a bare ``else`` so
            # that ADDING a fourth member is a visible refusal here instead of
            # a silent mapping onto whichever branch happened to be last.
            logger.warning(
                "crypto parse_from_market refused for %s: strike_type=%r is in "
                "SUPPORTED_STRIKE_TYPES but has no geometry mapping (#2283)",
                ticker or "<no ticker>",
                strike_type,
            )
            return None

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
        letter: str,
        strike: float,
        *,
        hour_et: int | None = None,
    ) -> ContractMetadata:
        """Build the LABEL-only metadata for a threshold-form crypto ticker.

        Args:
            letter: The ``T``/``B`` rung label from the ticker. It is carried
                into ``cache_key`` (two rungs of one event must not collide) and
                nowhere else. It is NOT mapped to a direction — see the module
                docstring for the two live ``T`` tickers that settle in opposite
                directions.
            hour_et: Hour component from alpha-format contracts (ET timezone).
                Kalshi crypto contracts use ET hours (e.g. 17 = 5PM ET = 22:00 UTC).
                When provided, ``expiry_hour_utc`` is set in the extra dict.
                When absent, defaults to end-of-day 23:59 UTC.
        """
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
            contract_type=UNVERIFIED_GEOMETRY,
            raw_id=contract_id,
            extra={
                "asset": asset,
                # The number printed in the ticker: a rung LABEL. Which side of
                # it settles YES is unknown here; `parse_from_market` overwrites
                # this with the venue's floor/cap for a tail.
                "strike": strike_val,
                "expiry_year": expiry_year,
                "expiry_month": expiry_month,
                "expiry_day": expiry_day,
                "expiry_hour_utc": expiry_hour_utc,
                "expiry_minute_utc": expiry_minute_utc,
                # NO "direction" key. Its absence is the point: a consumer that
                # wants one must get it from the venue via `parse_from_market`,
                # and a `.get("direction", <default>)` on this dict would be
                # defaulting, not reading.
                "cache_key": f"crypto:{asset}:{year}{month:02d}{day:02d}:{letter}{strike_val}",
            },
        )

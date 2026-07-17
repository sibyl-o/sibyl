"""Classify Kalshi contracts that form a scalar-bracket / threshold ladder.

A *scalar-bracket* event is a set of contracts on ONE underlying scalar print —
a crypto price at a point in time, a city's daily high temperature on a date,
or an economics release (a CPI print, a GDP estimate, an FOMC announcement) —
whose legs are therefore one CORRELATED exposure unit, not independent bets:

  * crypto price events are an exhaustive, mutually-exclusive **partition**
    (``KXBTC-26JUN0508-B62050`` / ``-B62150`` / … — exactly one settles YES);
  * weather threshold ladders are **cumulative / monotone**
    (``KXHIGHNY-26JUN12-T75`` / ``-T80`` / … — several may settle YES, and the
    same shape holds for ``KXLOW`` / ``KXSNOW`` / ``KXRAIN`` / ``KXWIND``);
  * economics *same-release* strike ladders (866-FU-3) — ``KXCPI-26JUL``
    ``-T0.1`` / ``-T0.2`` / … threshold legs off one BLS print (cumulative),
    and the FOMC outcome codes ``KXFEDDECISION-26JUL-{H0,H25,C25,…}`` (a
    mutually-exclusive partition of one announcement).

The market *structures* differ, but for correlated-exposure risk they are
the same: every leg settles off the SAME underlying print, so a deep ladder of
legs moves — and stops out — together (the kill-switch trip #382 failure mode).
Risk sizing therefore treats all legs of one such event as a single exposure
unit, and this module is the shared classifier for "is this contract such a leg,
and what is its event key" (CLAUDE.md "crypto/weather partitions";
``.claude/rules/kalshi-betting.md``).

Economics mixes both shapes, so its key groups by ``(indicator, period)``:
strikes of ONE release share a key, while genuinely-independent *periods*
(``KXGDP-26Q1`` vs ``Q2``, July vs August CPI) keep distinct keys and are
correctly NOT collapsed.

NOT scalar-bracket (``is_scalar_bracket`` → False, ``scalar_bracket_event_id`` →
None): binary 2-sided games (NFL/NHL/MLB — handled by ``binary_event_dedup``),
equities, futures, and economics ids the parser cannot period-key (generic /
unparseable forms fail OPEN — no guessed bucket, uncapped as before).
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Lazily-constructed, cached parser singletons. The parsers are stateless regex
# matchers; we cache the instances so the per-position hot path in the risk
# ladder (one call per held position per signal check) does not re-instantiate
# them. Imported lazily inside the accessor so importing this module never drags
# the domain packages onto the import path.
_crypto_parser: Any = None
_weather_parser: Any = None
_econ_parser: Any = None


def _parsers() -> tuple[Any, Any]:
    global _crypto_parser, _weather_parser
    if _crypto_parser is None:
        from sibyl.domains.crypto.parser import CryptoContractParser

        _crypto_parser = CryptoContractParser()
    if _weather_parser is None:
        from sibyl.domains.weather.parser import WeatherContractParser

        _weather_parser = WeatherContractParser()
    return _crypto_parser, _weather_parser


def _economics_parser() -> Any:
    global _econ_parser
    if _econ_parser is None:
        from sibyl.domains.economics.parser import EconomicsContractParser

        _econ_parser = EconomicsContractParser()
    return _econ_parser


# Contracts already warned about (one WARNING per distinct ticker per process)
# so a busy scan can't spam the log for the same uncappable form.
_uncappable_warned: set[str] = set()


def _uncappable(contract_id: str, reason: str) -> str | None:
    """Log (rate-limited) that a KNOWN-economics ticker can't be leg-capped, → None.

    Return type is ``str | None`` (always ``None``) so callers can write
    ``return _uncappable(...)`` inside ``_economics_event_id`` without mypy
    flagging a value-less return.

    ``can_handle`` said economics but we can't derive a ``(indicator, period)``
    key, so Layer-4c grouping is OFF for this leg. Returning ``None`` keeps the
    pre-existing (fail-open) behaviour; the WARNING makes the hole visible —
    the intended trigger is a new/changed Kalshi economics form the parser
    half-recognizes.
    """
    if contract_id not in _uncappable_warned:
        _uncappable_warned.add(contract_id)
        logger.warning(
            "scalar-bracket leg-cap OFF for economics %s (%s) — parser recognizes "
            "it but cannot period-key it; correlated legs on this event are "
            "UNCAPPED. Likely a new/changed Kalshi form; extend "
            "_economics_event_id.",
            contract_id,
            reason,
        )
    return None


def _economics_event_id(contract_id: str) -> str | None:
    """``(indicator, period)`` release key for an economics ladder leg, else None.

    Built from the :class:`EconomicsContractParser`'s parsed fields — never the
    raw ticker — because economics strike segments defeat a trailing-segment
    split (``KXFEDCOMBO-26MAR-0-T0`` carries TWO trailing segments; a bare
    strikeless ``KXCPI-26FEB`` has none). Per-series period grain:

    * monthly releases (CPI / PAYROLLS / RETAIL / PCE / UNEMPLOYMENT) →
      ``ECON:CPI:2026-07`` — one BLS/BEA print per (year, month);
    * GDP → ``ECON:GDP:2026Q2`` keyed on the parsed DATA quarter, which
      deliberately unifies the legacy quarter-keyed form (``KXGDP-26Q2``) with
      Kalshi's current release-date-keyed form (``KXGDP-26JUL30``, #1380): the
      paper book held legacy-form legs when the form switched, and both settle
      off the same quarter's print — one exposure unit;
    * FOMC ``KXFEDDECISION`` → per (year, month) meeting,
      e.g. ``ECON:FED_DECISION:2026-07`` — the outcome codes
      (``H0``/``H25``/``H26``/``C25``/``C26``) are a mutually-exclusive
      partition of one announcement, the live-traded exposure this closes.
      ``KXFEDCOMBO`` keeps a SEPARATE key deliberately: it is NOT the same
      settleable event as ``KXFEDDECISION`` — it adds a *dissent-count*
      dimension (rate decision AND how many members dissented), so its legs
      are correlated-but-not-identical, and it is currently dropped from the
      traded config (paper_economics.toml, 2026-07-16). Do NOT merge the two
      series into one key without re-verifying they settle off one print;
    * ``KXRATECUTCOUNT`` → per deadline date, ``ECON:RATE_CUTS:2026-12-31``
      (cumulative count thresholds off one path);
    * ``KXLCPIMAXYOY`` → per year, ``ECON:CPI_MAX_YOY:2027``.

    Fail-open, but LOUD: a ticker the parser does NOT recognize as economics
    (``can_handle`` False) yields ``None`` silently — not our domain. But a
    ticker the parser DOES claim yet we cannot period-key (a ``generic``
    result, or a form missing an expected field) means the leg-cap silently
    switches OFF for a known-economics contract — exactly what a Kalshi form
    change would produce (the domain went live 2026-07 and the GDP form
    already changed once). That case logs a rate-limited WARNING so the
    silent hole is visible, then still returns ``None`` (grouping on a guessed
    key would be worse than not grouping).
    """
    econ = _economics_parser()
    if not econ.can_handle(contract_id):
        return None  # not economics — silent, correct
    meta = econ.parse(contract_id)
    if meta is None or meta.contract_type == "generic":
        return _uncappable(contract_id, "parser returned no specific economics type")
    extra = meta.extra or {}
    indicator = extra.get("indicator")
    year = extra.get("year")
    if not indicator or year is None:
        return _uncappable(contract_id, f"missing indicator/year (type={meta.contract_type})")
    if meta.contract_type == "gdp":
        quarter = extra.get("quarter")
        if quarter is None:
            return _uncappable(contract_id, "gdp form has no quarter")
        return f"ECON:{indicator}:{year}Q{quarter}"
    if meta.contract_type == "cpi_max_yoy":
        return f"ECON:{indicator}:{year}"
    month = extra.get("month")
    if month is None:
        return _uncappable(contract_id, f"missing month (type={meta.contract_type})")
    if meta.contract_type == "rate_cuts":
        day = extra.get("day")
        if day is None:
            return _uncappable(contract_id, "rate_cuts form has no day")
        return f"ECON:{indicator}:{year}-{int(month):02d}-{int(day):02d}"
    return f"ECON:{indicator}:{year}-{int(month):02d}"


def is_scalar_bracket(contract_id: str) -> bool:
    """True iff ``contract_id`` is a leg of a crypto, weather, or economics
    scalar-bracket event.

    Crypto: any ``KX{BTC,ETH,SOL,AVAX}`` price contract. Weather: any
    ``KX{HIGH,LOW,SNOW,RAIN,WIND}`` threshold contract (incl. the ``FX-`` /
    ForecastEx and ``KXHIGHNY``-style compact forms). Economics: any release
    ladder leg the parser can period-key (see :func:`_economics_event_id`;
    866-FU-3). Every other contract — binary 2-sided games, futures, equities,
    unparseable economics forms — is False. Non-string input is False (never
    raises).
    """
    if not isinstance(contract_id, str):
        return False
    crypto, weather = _parsers()
    # bool(): the parsers are typed Any (lazy-imported), so can_handle() is Any.
    return bool(
        crypto.can_handle(contract_id)
        or weather.can_handle(contract_id)
        or _economics_event_id(contract_id) is not None
    )


def scalar_bracket_event_id(contract_id: str) -> str | None:
    """Upper-cased key grouping all legs of one scalar-bracket event, else ``None``.

    The key is opaque — used only for grouping and the human reason string,
    never sent to an exchange — and upper-cased so letter-case cannot split a
    partition. Distinct assets / cities / dates / metrics yield distinct keys,
    so independent events stay separate; ``None`` for every non-scalar-bracket
    contract. Two key derivations, by domain:

    * **crypto** — the contract id minus its trailing strike segment, via
      :func:`sibyl.exchanges.kalshi.dedup.event_ticker_of`
      (``KXBTC-26JUN0508-B62050`` / ``-T54200`` → ``KXBTC-26JUN0508``). This is
      safe because a live crypto contract id always carries a strike segment;
      a (production-unreachable) strikeless ``KXBTC-26JUN0508`` over-strips to
      the bare asset ``KXBTC`` — inherited behaviour, gated by that invariant.
    * **weather** — built from the parser's already-clean
      ``(contract_type, target_date, city)`` rather than the raw ticker, so a
      *negative*-temperature strike (``…-T-5``, whose leading ``-`` would fool a
      trailing-segment split) and the ``FX-`` venue prefix can never split one
      ``(city, date, metric)`` event across buckets. ``KXHIGHNY-26JUN12-T75`` /
      ``-T-5`` and ``FX-KXHIGHNY-26JUN12-T75`` all → ``WX:DAILY_HIGH:2026-06-12:NY``.
    * **economics** (866-FU-3) — built from the parser's ``(indicator, period)``
      fields via :func:`_economics_event_id`, so all strikes of ONE release
      share a key while distinct periods stay separate.
      ``KXCPI-26JUL-T0.1`` / ``-T0.2`` → ``ECON:CPI:2026-07``;
      ``KXGDP-26JUL30-T1.5`` and legacy ``KXGDP-26Q2-T2.0`` → ``ECON:GDP:2026Q2``
      (one quarter's print, both ticker forms); ``KXFEDDECISION-26JUL-C25`` →
      ``ECON:FED_DECISION:2026-07``. Unparseable/generic economics ids → None
      (fail open, uncapped).
    """
    if not isinstance(contract_id, str):
        return None
    crypto, weather = _parsers()
    if crypto.can_handle(contract_id):
        from sibyl.exchanges.kalshi.dedup import event_ticker_of

        return event_ticker_of(contract_id).upper()

    wmeta = weather.parse(contract_id)
    if wmeta is not None:
        extra = wmeta.extra or {}
        date = extra.get("target_date")
        city = extra.get("city")
        if date and city:
            return f"WX:{wmeta.contract_type}:{date}:{city}".upper()

    return _economics_event_id(contract_id)

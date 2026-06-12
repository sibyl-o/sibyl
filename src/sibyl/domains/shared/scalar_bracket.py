"""Classify Kalshi contracts that form a scalar-bracket / threshold ladder.

A *scalar-bracket* event is a set of contracts on ONE underlying scalar print —
a crypto price at a point in time, or a city's daily high temperature on a date —
whose legs are therefore one CORRELATED exposure unit, not independent bets:

  * crypto price events are an exhaustive, mutually-exclusive **partition**
    (``KXBTC-26JUN0508-B62050`` / ``-B62150`` / … — exactly one settles YES);
  * weather threshold ladders are **cumulative / monotone**
    (``KXHIGHNY-26JUN12-T75`` / ``-T80`` / … — several may settle YES, and the
    same shape holds for ``KXLOW`` / ``KXSNOW`` / ``KXRAIN`` / ``KXWIND``).

The two market *structures* differ, but for correlated-exposure risk they are
the same: every leg settles off the SAME underlying print, so a deep ladder of
legs moves — and stops out — together (the kill-switch trip #382 failure mode).
Risk sizing therefore treats all legs of one such event as a single exposure
unit, and this module is the shared classifier for "is this contract such a leg,
and what is its event key" (CLAUDE.md "crypto/weather partitions";
``.claude/rules/kalshi-betting.md``).

NOT scalar-bracket (``is_scalar_bracket`` → False, ``scalar_bracket_event_id`` →
None): binary 2-sided games (NFL/NHL/MLB — handled by ``binary_event_dedup``),
genuinely-independent multi-period markets (economics ``KXGDP-26Q1`` vs ``Q2`` —
*different releases*, correctly NOT collapsed), equities, and futures.

Known deferred gap (tracked as ``866-FU-3`` in ``TODOS.md``): economics
*same-release* strike ladders — e.g. ``KXCPI-26JUN`` ``-T2.0`` / ``-T2.5`` /
``-B3.0`` legs off one CPI print — are the IDENTICAL correlated-leg trap
(one underlying print, legs that stop out together) but are still classified
False here, so they are uncapped. Closing that needs an economics-aware key that
groups by ``(indicator, period)`` while keeping distinct *periods* separate; it
is deliberately out of scope for this crypto+weather pass.
"""

from __future__ import annotations

from typing import Any

# Lazily-constructed, cached parser singletons. The parsers are stateless regex
# matchers; we cache the instances so the per-position hot path in the risk
# ladder (one call per held position per signal check) does not re-instantiate
# them. Imported lazily inside the accessor so importing this module never drags
# the domain packages onto the import path.
_crypto_parser: Any = None
_weather_parser: Any = None


def _parsers() -> tuple[Any, Any]:
    global _crypto_parser, _weather_parser
    if _crypto_parser is None:
        from sibyl.domains.crypto.parser import CryptoContractParser

        _crypto_parser = CryptoContractParser()
    if _weather_parser is None:
        from sibyl.domains.weather.parser import WeatherContractParser

        _weather_parser = WeatherContractParser()
    return _crypto_parser, _weather_parser


def is_scalar_bracket(contract_id: str) -> bool:
    """True iff ``contract_id`` is a leg of a crypto or weather scalar-bracket event.

    Crypto: any ``KX{BTC,ETH,SOL,AVAX}`` price contract. Weather: any
    ``KX{HIGH,LOW,SNOW,RAIN,WIND}`` threshold contract (incl. the ``FX-`` /
    ForecastEx and ``KXHIGHNY``-style compact forms). Every other contract —
    binary 2-sided games, independent multi-strike markets, futures — is False.
    Non-string input is False (never raises).
    """
    if not isinstance(contract_id, str):
        return False
    crypto, weather = _parsers()
    # bool(): the parsers are typed Any (lazy-imported), so can_handle() is Any.
    return bool(crypto.can_handle(contract_id) or weather.can_handle(contract_id))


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

    return None

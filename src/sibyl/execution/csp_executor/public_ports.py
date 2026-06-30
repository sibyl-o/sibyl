"""Public.com adapters for the CSP executor's chain + spot ports.

Public.com is the operator's primary commission-free broker; its API bundles
real-time OPRA option chains with INLINE greeks at no extra data fee (verified
live 2026-06-30). This replaces the Alpaca paper feed, which lacked an OPRA
subscription and returned bid=0/iv=0 for every contract — the wall that left the
engine placing nothing.

One ``get_options_chain`` call returns ``resp.puts``: a list of quotes each with
``.instrument.symbol`` (OSI), ``.bid`` / ``.ask`` (Decimal), ``.open_interest``,
and ``.option_details.{strike_price, greeks.{delta, implied_volatility, ...}}``.
So bid/ask + delta + IV arrive together — no second greeks call.

The pure ``build_put_chain`` maps those quotes to ``ChainData`` and is unit-tested
with mocks; the I/O classes are integration-verified by the dry-run.
"""

from __future__ import annotations

import logging
from datetime import date

from sibyl.execution.csp_executor.core import ChainData, OptionQuote

logger = logging.getLogger(__name__)


def _to_cents(x: object) -> int | None:
    """Decimal/float dollars → integer cents, or None if unusable."""
    if x is None:
        return None
    try:
        return round(float(x) * 100)  # type: ignore[arg-type]  # Decimal/float at runtime
    except (TypeError, ValueError):
        return None


def build_put_chain(
    underlying: str, spot_cents: int, put_quotes: list[object], expiry: date
) -> ChainData | None:
    """Pure: assemble a ChainData of puts from Public ``resp.puts`` quote objects.

    Drops quotes with no bid, no greeks, or an unparseable strike. Returns None
    if nothing usable survives (so the executor records a clean "no chain"
    rejection rather than crashing).
    """
    puts: list[OptionQuote] = []
    for q in put_quotes:
        details = getattr(q, "option_details", None)
        greeks = getattr(details, "greeks", None)
        if details is None or greeks is None:
            continue
        bid_cents = _to_cents(getattr(q, "bid", None))
        if bid_cents is None or bid_cents <= 0:
            continue
        strike_cents = _to_cents(getattr(details, "strike_price", None))
        if strike_cents is None or strike_cents <= 0:
            continue
        occ = getattr(getattr(q, "instrument", None), "symbol", "")
        if not occ:
            continue
        try:
            delta = float(greeks.delta)
            iv = float(greeks.implied_volatility)
        except (TypeError, ValueError, AttributeError):
            continue
        puts.append(
            OptionQuote(
                occ_symbol=occ,
                expiry=expiry,
                strike_cents=strike_cents,
                bid_cents=bid_cents,
                iv=iv,
                delta=delta,
                ask_cents=_to_cents(getattr(q, "ask", None)) or 0,
            )
        )
    if not puts or spot_cents <= 0:
        return None
    return ChainData(underlying=underlying, spot_cents=spot_cents, puts=tuple(puts))


def pick_expiry(expirations: list[str], today: date, min_dte: int, max_dte: int) -> str | None:
    """Choose the listed expiry within [min_dte, max_dte] closest to the band's
    midpoint (so the CSP sells ~one canonical tenor). Returns the ISO string, or
    None if none fall in the window."""
    target = (min_dte + max_dte) / 2.0
    best: tuple[float, str] | None = None
    for iso in expirations:
        try:
            dte = (date.fromisoformat(iso) - today).days
        except (ValueError, TypeError):
            continue
        if min_dte <= dte <= max_dte:
            score = abs(dte - target)
            if best is None or score < best[0]:
                best = (score, iso)
    return best[1] if best is not None else None


async def _spot_cents(client: object, ticker: str) -> int:
    """Underlying mid (cents) from a Public equity quote; 0 on any failure."""
    try:
        md = await client.get_market_data(ticker)  # type: ignore[attr-defined]
    except Exception:
        logger.warning("public spot fetch failed for %s", ticker, exc_info=True)
        return 0
    bid = getattr(md, "yes_bid_cents", 0) or 0
    ask = getattr(md, "yes_ask_cents", 0) or 0
    if bid > 0 and ask > 0:
        return round((bid + ask) / 2)
    last = getattr(md, "last_price_cents", 0) or 0
    return int(last or bid or ask)


class PublicChainSource:
    """Fetch the put chain + inline greeks for one underlying from Public.com."""

    def __init__(self, client: object) -> None:
        self._client = client

    async def get_put_chain(self, ticker: str, *, min_dte: int, max_dte: int) -> ChainData | None:
        try:
            expirations = await self._client.get_option_expirations(ticker)  # type: ignore[attr-defined]
        except Exception:
            logger.warning("public expirations fetch failed for %s", ticker, exc_info=True)
            return None
        expiry_iso = pick_expiry(expirations or [], date.today(), min_dte, max_dte)
        if expiry_iso is None:
            return None
        try:
            chain = await self._client.get_options_chain(ticker, expiry_iso)  # type: ignore[attr-defined]
        except Exception:
            logger.warning("public chain fetch failed for %s %s", ticker, expiry_iso, exc_info=True)
            return None
        spot = await _spot_cents(self._client, ticker)
        puts = list(getattr(chain, "puts", []) or [])
        return build_put_chain(ticker, spot, puts, date.fromisoformat(expiry_iso))


class PublicSpotSource:
    """Underlying spot (cents) from Public.com, for settling expirations."""

    def __init__(self, client: object) -> None:
        self._client = client

    async def get_spot_cents(self, ticker: str) -> int:
        return await _spot_cents(self._client, ticker)

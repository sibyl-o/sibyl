"""Alpaca adapters for the CSP executor ports.

Thin wrappers over the async ``AlpacaClient`` (options chain, snapshots with
greeks, order placement, positions). The pure mapping helpers
(``parse_occ_underlying``, ``build_chain``) are split out so they unit-test
without a live broker; the I/O classes are integration-verified by the
dry-run smoke test at cutover.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta

from sibyl.execution.csp_executor.core import BookState, ChainData, OptionQuote, OrderIntent
from sibyl.execution.csp_executor.ports import OrderResult

logger = logging.getLogger(__name__)

# OCC symbol: ROOT(1-6 alpha) + YYMMDD + C|P + strike(8 digits, thousandths).
_OCC_RE = re.compile(r"^(?P<root>[A-Z]{1,6})(?P<ymd>\d{6})(?P<cp>[CP])(?P<strike>\d{8})$")


def parse_occ_underlying(occ: str) -> str | None:
    """Underlying root from an OCC option symbol, or None if it isn't one."""
    m = _OCC_RE.match(occ.strip().upper())
    return m.group("root") if m else None


def occ_is_put(occ: str) -> bool:
    m = _OCC_RE.match(occ.strip().upper())
    return m is not None and m.group("cp") == "P"


@dataclass(frozen=True)
class _RawContract:
    occ_symbol: str
    expiration_date: str  # ISO
    strike_price: float
    bid_price: float
    ask_price: float
    iv: float
    delta: float


def build_chain(underlying: str, spot_cents: int, raws: list[_RawContract]) -> ChainData | None:
    """Pure: assemble a ChainData of puts from raw Alpaca contract+snapshot rows.

    Drops rows with no bid or an unparseable expiry. Returns None if nothing
    usable survives (so the executor records a clean "no chain" rejection).
    """
    puts: list[OptionQuote] = []
    for r in raws:
        try:
            expiry = date.fromisoformat(r.expiration_date)
        except (ValueError, TypeError):
            continue
        bid_cents = round(r.bid_price * 100)
        if bid_cents <= 0:
            continue
        puts.append(
            OptionQuote(
                occ_symbol=r.occ_symbol,
                expiry=expiry,
                strike_cents=round(r.strike_price * 100),
                bid_cents=bid_cents,
                iv=r.iv,
                delta=r.delta,
                ask_cents=round(r.ask_price * 100),
            )
        )
    if not puts or spot_cents <= 0:
        return None
    return ChainData(underlying=underlying, spot_cents=spot_cents, puts=tuple(puts))


class AlpacaChainSource:
    """Fetch the put chain + greeks for one underlying from Alpaca."""

    def __init__(self, client: object) -> None:
        self._client = client

    async def get_put_chain(self, ticker: str, *, min_dte: int, max_dte: int) -> ChainData | None:
        today = date.today()
        gte = (today + timedelta(days=min_dte)).isoformat()
        lte = (today + timedelta(days=max_dte)).isoformat()
        contracts = await self._client.get_options_chain(  # type: ignore[attr-defined]
            ticker, option_type="put", expiration_date_gte=gte, expiration_date_lte=lte
        )
        if not contracts:
            return None
        symbols = [c.symbol for c in contracts]
        snaps = await self._client.get_options_snapshot(symbols)  # type: ignore[attr-defined]
        quotes = await self._client.get_batch_quotes([ticker])  # type: ignore[attr-defined]
        spot_cents = _spot_cents_from_quote(quotes.get(ticker))
        raws: list[_RawContract] = []
        for c in contracts:
            snap = snaps.get(c.symbol)
            if snap is None:
                continue
            raws.append(
                _RawContract(
                    occ_symbol=c.symbol,
                    expiration_date=c.expiration_date,
                    strike_price=c.strike_price,
                    bid_price=snap.bid_price,
                    ask_price=snap.ask_price,
                    iv=snap.implied_volatility,
                    delta=snap.delta,
                )
            )
        return build_chain(ticker, spot_cents, raws)


def _spot_cents_from_quote(md: object | None) -> int:
    if md is None:
        return 0
    bid = float(getattr(md, "bid_price", 0) or 0)
    ask = float(getattr(md, "ask_price", 0) or 0)
    if bid > 0 and ask > 0:
        return round((bid + ask) / 2 * 100)
    return round((bid or ask) * 100)


class AlpacaBookSource:
    """Current open CSP book = short-put option positions on Alpaca."""

    def __init__(self, client: object, sector_of: dict[str, str] | None = None) -> None:
        self._client = client
        self._sector_of = sector_of or {}

    async def current_book(self) -> BookState:
        positions = await self._client.get_positions()  # type: ignore[attr-defined]
        tickers: list[str] = []
        sectors: list[str] = []
        for p in positions:
            occ = str(getattr(p, "contract_id", "") or getattr(p, "symbol", ""))
            if not occ_is_put(occ):
                continue
            # AlpacaClient stores quantity UNSIGNED with side=SELL for shorts.
            # A cash-secured put is a SOLD put → side == sell. Anything else
            # (a long put hedge) is not an open CSP.
            side = getattr(p, "side", None)
            side_val = getattr(side, "value", side)
            if side_val != "sell":
                continue
            root = parse_occ_underlying(occ)
            if root is None:
                continue
            tickers.append(root)
            sectors.append(self._sector_of.get(root, "_unmapped"))
        return BookState(active_tickers=frozenset(tickers), active_sectors=tuple(sectors))


class AlpacaSpotSource:
    """Latest underlying mid (in cents) from Alpaca, for settling expirations."""

    def __init__(self, client: object) -> None:
        self._client = client

    async def get_spot_cents(self, ticker: str) -> int:
        quotes = await self._client.get_batch_quotes([ticker])  # type: ignore[attr-defined]
        return _spot_cents_from_quote(quotes.get(ticker))


class AlpacaBroker:
    """Sell-to-open cash-secured puts via Alpaca."""

    def __init__(self, client: object) -> None:
        self._client = client

    async def sell_put(self, intent: OrderIntent, *, client_order_id: str) -> OrderResult:
        from sibyl.markets.base import Side

        try:
            order = await self._client.place_options_order(  # type: ignore[attr-defined]
                symbol=intent.occ_symbol,
                side=Side.SELL,
                qty=intent.quantity,
                limit_price_cents=intent.limit_price_cents,
                order_id=client_order_id,
            )
        except Exception as exc:  # noqa: BLE001 — surface, don't crash the run
            logger.warning("csp sell_put failed for %s: %s", intent.occ_symbol, exc)
            return OrderResult(client_order_id=client_order_id, accepted=False, error=str(exc))
        return OrderResult(
            client_order_id=client_order_id,
            accepted=True,
            broker_order_id=str(getattr(order, "id", "") or ""),
            status=str(getattr(order, "status", "") or ""),
        )

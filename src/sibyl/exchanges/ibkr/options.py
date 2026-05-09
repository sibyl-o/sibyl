"""IBKR options chain + Greeks helpers.

Wraps the small subset of `ib_async` calls needed to enumerate listed
options on an underlying (`get_option_chain`) and pull a Greeks
snapshot (`get_option_greeks_snapshot`) or a streaming subscription
(`subscribe_option_greeks`).

These are kept in a separate module from `client.py` so:
- the IBKRClient surface stays focused on order/position bookkeeping
- the options helpers can be unit-tested against a mocked `ib` object
  without dragging the rest of MarketClient compliance into the fixture

The pricing math intentionally lives in OCaml DX (BS/SVI/SABR/Heston)
— this module is an ingest path, not a pricing replacement.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OptionExpiry:
    expiry: str  # YYYYMMDD
    strikes: tuple[float, ...]
    exchange: str
    multiplier: int


@dataclass
class OptionGreeksSnapshot:
    underlying: str
    expiry: str
    strike: float
    right: str  # 'C' or 'P'
    bid: float = 0.0
    ask: float = 0.0
    last: float = 0.0
    iv: float = float("nan")
    delta: float = float("nan")
    gamma: float = float("nan")
    vega: float = float("nan")
    theta: float = float("nan")
    underlying_price: float = float("nan")
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class OptionSubscription:
    """Handle returned by subscribe_option_greeks. await unsubscribe()
    to release the IBKR market-data line (these are limited per pacing
    tier — the caller MUST clean up)."""

    underlying: str
    expiry: str
    strike: float
    right: str
    _cancel: Callable[[], Awaitable[None]]

    async def unsubscribe(self) -> None:
        await self._cancel()


# ---------------------------------------------------------------------
# Public helpers (call with a connected ib_async.IB instance)
# ---------------------------------------------------------------------


async def get_option_chain(
    ib: Any,
    underlying: str,
    *,
    exchange_filter: str = "SMART",
    expiry_filter: str | None = None,
) -> list[OptionExpiry]:
    """Enumerate listed expirations + strikes for an equity underlying.

    Uses `reqSecDefOptParamsAsync` which is the IBKR-blessed way to
    discover the option chain without making thousands of contract
    detail calls.
    """
    try:
        from ib_async import Stock as IBStock
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("ib_async not installed") from exc

    underlying = underlying.upper()
    stock = IBStock(underlying, "SMART", "USD")
    qualified = await ib.qualifyContractsAsync(stock)
    if not qualified:
        logger.warning("IBKR: could not qualify underlying %s", underlying)
        return []
    con_id = qualified[0].conId

    chains = await ib.reqSecDefOptParamsAsync(
        underlying, "", "STK", con_id
    )
    out: list[OptionExpiry] = []
    for ch in chains or []:
        if exchange_filter and ch.exchange != exchange_filter:
            continue
        for expiry in sorted(ch.expirations):
            if expiry_filter and expiry != expiry_filter:
                continue
            out.append(
                OptionExpiry(
                    expiry=str(expiry),
                    strikes=tuple(sorted(float(s) for s in ch.strikes)),
                    exchange=str(ch.exchange),
                    multiplier=int(ch.multiplier) if str(ch.multiplier).isdigit() else 100,
                )
            )
    return out


async def get_option_greeks_snapshot(
    ib: Any,
    underlying: str,
    expiry: str,
    strike: float,
    right: str,
    *,
    timeout: float = 8.0,
) -> OptionGreeksSnapshot:
    """One-shot Greeks snapshot for a single option contract.

    Uses `reqMktDataAsync` with snapshot=True so no streaming line is
    held open. Returns NaN for any greek IBKR didn't compute (e.g.
    far-OTM or no theo model available).
    """
    try:
        from ib_async import Option as IBOption
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("ib_async not installed") from exc

    right = right.upper()
    if right not in ("C", "P"):
        raise ValueError(f"right must be 'C' or 'P' (got {right!r})")

    contract = IBOption(underlying.upper(), expiry, strike, right, "SMART")
    qualified = await ib.qualifyContractsAsync(contract)
    if not qualified:
        return OptionGreeksSnapshot(
            underlying=underlying.upper(),
            expiry=expiry,
            strike=strike,
            right=right,
        )
    qualified_contract = qualified[0]

    # snapshot=True fetches one-shot top-of-book + greeks then auto-cancels.
    ticker = ib.reqMktData(qualified_contract, "", True, False)

    # Wait until either modelGreeks or bid/ask is populated (or timeout).
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        if ticker.modelGreeks or (ticker.bid and ticker.ask):
            break
        await asyncio.sleep(0.05)

    g = ticker.modelGreeks
    snap = OptionGreeksSnapshot(
        underlying=underlying.upper(),
        expiry=expiry,
        strike=strike,
        right=right,
        bid=float(ticker.bid) if ticker.bid and ticker.bid > 0 else 0.0,
        ask=float(ticker.ask) if ticker.ask and ticker.ask > 0 else 0.0,
        last=float(ticker.last) if ticker.last and ticker.last > 0 else 0.0,
    )
    if g is not None:
        snap.iv = _safe(g.impliedVol)
        snap.delta = _safe(g.delta)
        snap.gamma = _safe(g.gamma)
        snap.vega = _safe(g.vega)
        snap.theta = _safe(g.theta)
        snap.underlying_price = _safe(g.undPrice)
    return snap


async def subscribe_option_greeks(
    ib: Any,
    underlying: str,
    expiry: str,
    strike: float,
    right: str,
    callback: Callable[[OptionGreeksSnapshot], None],
) -> OptionSubscription:
    """Stream Greeks for a single option contract.

    Wires `ib_async.Ticker.updateEvent` to a callback that yields a
    fresh `OptionGreeksSnapshot` on every IB tick. Caller MUST hold the
    returned `OptionSubscription` and call `await sub.unsubscribe()`
    when done — leaked subscriptions exhaust the IB pacing line budget
    (default 100 simultaneous market-data lines per Gateway).
    """
    try:
        from ib_async import Option as IBOption
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("ib_async not installed") from exc

    right = right.upper()
    if right not in ("C", "P"):
        raise ValueError(f"right must be 'C' or 'P' (got {right!r})")

    contract = IBOption(underlying.upper(), expiry, strike, right, "SMART")
    qualified = await ib.qualifyContractsAsync(contract)
    if not qualified:
        raise RuntimeError(f"could not qualify option {underlying} {expiry} {strike}{right}")
    qualified_contract = qualified[0]

    # snapshot=False = streaming
    ticker = ib.reqMktData(qualified_contract, "", False, False)

    def _on_update(t: Any) -> None:
        snap = OptionGreeksSnapshot(
            underlying=underlying.upper(),
            expiry=expiry,
            strike=strike,
            right=right,
            bid=float(t.bid) if t.bid and t.bid > 0 else 0.0,
            ask=float(t.ask) if t.ask and t.ask > 0 else 0.0,
            last=float(t.last) if t.last and t.last > 0 else 0.0,
        )
        g = t.modelGreeks
        if g is not None:
            snap.iv = _safe(g.impliedVol)
            snap.delta = _safe(g.delta)
            snap.gamma = _safe(g.gamma)
            snap.vega = _safe(g.vega)
            snap.theta = _safe(g.theta)
            snap.underlying_price = _safe(g.undPrice)
        try:
            callback(snap)
        except Exception:  # noqa: BLE001
            logger.exception("option greeks callback raised")

    ticker.updateEvent += _on_update

    async def _cancel() -> None:
        try:
            ticker.updateEvent -= _on_update
        except Exception:  # noqa: BLE001
            logger.debug("ticker.updateEvent unbind failed", exc_info=True)
        try:
            ib.cancelMktData(qualified_contract)
        except Exception:  # noqa: BLE001
            logger.debug("cancelMktData failed", exc_info=True)

    return OptionSubscription(
        underlying=underlying.upper(),
        expiry=expiry,
        strike=strike,
        right=right,
        _cancel=_cancel,
    )


def _safe(val: Any) -> float:
    if val is None:
        return float("nan")
    try:
        f = float(val)
    except (ValueError, TypeError):
        return float("nan")
    # IBKR sentinels: -1, -100 mean "unavailable" depending on the field.
    if f in (-1.0, -100.0):
        return float("nan")
    return f

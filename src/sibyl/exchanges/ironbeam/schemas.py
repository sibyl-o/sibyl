"""Pure mapping + parsing between Sibyl types and the Ironbeam REST API.

Ironbeam (a CME-member FCM with a daemon-free REST+WebSocket API) is the
lower-friction alternative to IBKR/ib_async for Sibyl's futures overlay (no
always-on IB Gateway). This module holds the side-effect-free translation so it
unit-tests without a broker or network:

- symbol mapping: Sibyl ``{ROOT}{MonthCode}{YY}`` (e.g. ``MESM26``) ⇄ Ironbeam
  ``EXCHANGE:ROOT.MonthCodeYY`` (e.g. ``XCME:MES.M26``);
- order-body construction (Sibyl ``Order`` → Ironbeam ``/order/{acct}/place`` body);
- response parsers (Ironbeam order/position/fill/balance/quote JSON → Sibyl types).

Money: Sibyl ``price_cents`` for a future is the price × 100 (ES 5280.25 →
528025); Ironbeam quotes/limits are decimal dollars (5280.25). Convert at the
boundary, never in between.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from sibyl.markets.base import (
    Fill,
    MarketData,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
)

# CME family root → Ironbeam exchange prefix. Covers the TSMOM/overlay universe
# (ES/MES/NQ/MNQ/RTY/M2K/YM/MYM on CME; ZN/ZB/ZF/ZT on CBOT; GC/SI on COMEX;
# CL/NG on NYMEX; VX on CFE). Unknown roots fall back to XCME (most CME-listed).
EXCHANGE_BY_ROOT: dict[str, str] = {
    "ES": "XCME",
    "MES": "XCME",
    "NQ": "XCME",
    "MNQ": "XCME",
    "RTY": "XCME",
    "M2K": "XCME",
    "YM": "XCME",
    "MYM": "XCME",
    "6E": "XCME",
    "6J": "XCME",
    "6B": "XCME",
    "ZN": "XCBT",
    "ZB": "XCBT",
    "ZF": "XCBT",
    "ZT": "XCBT",
    "ZC": "XCBT",
    "ZS": "XCBT",
    "GC": "XCEC",
    "SI": "XCEC",
    "HG": "XCEC",
    "CL": "XNYM",
    "NG": "XNYM",
    "RB": "XNYM",
    "VX": "XCBF",
}
DEFAULT_EXCHANGE = "XCME"

# Sibyl contract_id: ROOT + single CME month code + 2-digit year. Root is matched
# non-greedily so the month-code letter set disambiguates (e.g. M2K + M + 26).
_CONTRACT_RE = re.compile(r"^(?P<root>[A-Z0-9]+?)(?P<mc>[FGHJKMNQUVXZ])(?P<yy>\d{2})$")


def to_ironbeam_symbol(contract_id: str) -> str:
    """``MESM26`` → ``XCME:MES.M26``. Raises ValueError on an unparseable id."""
    m = _CONTRACT_RE.match(contract_id.strip().upper())
    if m is None:
        raise ValueError(f"unparseable futures contract_id: {contract_id!r}")
    root = m.group("root")
    exch = EXCHANGE_BY_ROOT.get(root, DEFAULT_EXCHANGE)
    return f"{exch}:{root}.{m.group('mc')}{m.group('yy')}"


def from_ironbeam_symbol(sym: str) -> str:
    """``XCME:MES.M26`` → ``MESM26``. Raises ValueError on a malformed symbol."""
    try:
        _exch, rest = sym.split(":", 1)
        root, mcyy = rest.split(".", 1)
    except ValueError as exc:
        raise ValueError(f"malformed Ironbeam symbol: {sym!r}") from exc
    return f"{root}{mcyy}"


def _side_to_ironbeam(side: Side) -> str:
    return "BUY" if side == Side.BUY else "SELL"


def _side_from_ironbeam(s: str) -> Side:
    return Side.BUY if str(s).upper() == "BUY" else Side.SELL


_STATUS_MAP = {
    "PENDING": OrderStatus.PENDING,
    "SUBMITTED": OrderStatus.PENDING,
    "WORKING": OrderStatus.OPEN,
    "OPEN": OrderStatus.OPEN,
    "ACCEPTED": OrderStatus.OPEN,
    "PARTIAL": OrderStatus.PARTIAL,
    "PARTIALLYFILLED": OrderStatus.PARTIAL,
    "FILLED": OrderStatus.FILLED,
    "COMPLETE": OrderStatus.FILLED,
    "CANCELLED": OrderStatus.CANCELLED,
    "CANCELED": OrderStatus.CANCELLED,
    "EXPIRED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
}


def _status_from_ironbeam(s: object) -> OrderStatus:
    return _STATUS_MAP.get(str(s).upper().replace("_", "").replace(" ", ""), OrderStatus.PENDING)


def _dollars_to_cents(x: object) -> int:
    try:
        return round(float(x) * 100)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


def order_to_body(order: Order, account_id: str) -> dict:
    """Sibyl ``Order`` → Ironbeam ``/order/{accountId}/place`` body.

    All Sibyl orders carry a limit price (``price_cents`` ≥ 1 per the dataclass
    invariant), so we always send a day LIMIT order at that price. Bracket
    (takeProfitOffset/stopLossOffset) is intentionally omitted — the TSMOM
    overlay uses plain entry/exit limits, and Ironbeam silently drops absolute
    TP/SL prices, so a half-correct bracket is worse than none.
    """
    return {
        "accountId": account_id,
        "exchSym": to_ironbeam_symbol(order.contract_id),
        "side": _side_to_ironbeam(order.side),
        "quantity": order.quantity,
        "orderType": "LIMIT",
        "limitPrice": order.price_cents / 100.0,
        "duration": "DAY",
    }


def parse_order(d: dict, *, fallback: Order | None = None) -> Order:
    """Ironbeam order JSON → Sibyl ``Order``. ``fallback`` supplies the original
    contract/side/price when the broker echo omits them (e.g. a bare place ack)."""
    contract_id = (
        from_ironbeam_symbol(d["exchSym"])
        if d.get("exchSym")
        else (fallback.contract_id if fallback else "")
    )
    side = (
        _side_from_ironbeam(d["side"])
        if d.get("side")
        else (fallback.side if fallback else Side.BUY)
    )
    price_cents = _dollars_to_cents(d.get("limitPrice")) or (
        fallback.price_cents if fallback else 1
    )
    qty = int(d.get("quantity", fallback.quantity if fallback else 1) or 1)
    return Order(
        order_id=str(d.get("orderId") or d.get("id") or (fallback.order_id if fallback else "")),
        contract_id=contract_id,
        side=side,
        price_cents=max(1, price_cents),
        quantity=max(1, qty),
        order_type=OrderType.LIMIT,
        status=_status_from_ironbeam(d.get("status")),
        filled_quantity=int(d.get("filledQuantity", d.get("filled", 0)) or 0),
        avg_fill_price_cents=_dollars_to_cents(d.get("avgFillPrice")),
        exchange_order_id=str(d.get("orderId") or d.get("id") or ""),
    )


def parse_position(d: dict, *, multiplier: int = 1) -> Position | None:
    """Ironbeam position JSON → Sibyl ``Position``. Net quantity sets the side;
    a flat (0) position returns None. ``multiplier`` is the contract point value
    (ES=50) so P&L math is correct."""
    qty_raw = d.get("netQuantity", d.get("quantity", d.get("net", 0)))
    try:
        net = int(float(qty_raw))
    except (TypeError, ValueError):
        return None
    if net == 0:
        return None
    sym = d.get("exchSym") or d.get("symbol") or ""
    try:
        contract_id = from_ironbeam_symbol(sym) if ":" in sym else sym
    except ValueError:
        contract_id = sym
    return Position(
        contract_id=contract_id,
        side=Side.BUY if net > 0 else Side.SELL,
        quantity=abs(net),
        avg_entry_cents=_dollars_to_cents(d.get("avgPrice", d.get("averagePrice", 0))),
        asset_class="future",
        multiplier=multiplier,
    )


def parse_fill(d: dict) -> Fill:
    """Ironbeam fill JSON → Sibyl ``Fill``."""
    sym = d.get("exchSym", "")
    try:
        contract_id = from_ironbeam_symbol(sym) if ":" in sym else sym
    except ValueError:
        contract_id = sym
    return Fill(
        fill_id=str(d.get("fillId") or d.get("id") or ""),
        order_id=str(d.get("orderId") or ""),
        contract_id=contract_id,
        side=_side_from_ironbeam(d.get("side", "BUY")),
        price_cents=_dollars_to_cents(d.get("price")),
        quantity=int(d.get("quantity", 0) or 0),
    )


def balance_cents_from(d: dict) -> int:
    """Pull total account equity (cents) from an Ironbeam balance payload —
    prefers netLiquidity/totalEquity, falls back to cashBalance."""
    for key in ("netLiquidity", "totalEquity", "cashBalance", "balance"):
        if d.get(key) is not None:
            return _dollars_to_cents(d[key])
    return 0


def parse_quote(d: dict, contract_id: str) -> MarketData:
    """Ironbeam quote JSON → Sibyl ``MarketData`` (futures price × 100 = cents)."""
    return MarketData(
        contract_id=contract_id,
        last_price_cents=_dollars_to_cents(d.get("last", d.get("lastPrice", 0))),
        yes_bid_cents=_dollars_to_cents(d.get("bid", d.get("bidPrice", 0))),
        yes_ask_cents=_dollars_to_cents(d.get("ask", d.get("askPrice", 0))),
        volume_24h=int(d.get("volume", 0) or 0),
        open_interest=int(d.get("openInterest", 0) or 0),
        timestamp=datetime.now(UTC),
    )

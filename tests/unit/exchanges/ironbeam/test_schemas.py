"""Tests for the pure Ironbeam <-> Sibyl mapping."""

from __future__ import annotations

import pytest

from sibyl.exchanges.ironbeam.schemas import (
    balance_cents_from,
    from_ironbeam_symbol,
    order_to_body,
    parse_fill,
    parse_order,
    parse_position,
    parse_quote,
    to_ironbeam_symbol,
)
from sibyl.markets.base import Order, OrderStatus, Side


def test_symbol_roundtrip_and_exchange_prefix():
    assert to_ironbeam_symbol("MESM26") == "XCME:MES.M26"
    assert to_ironbeam_symbol("ESZ25") == "XCME:ES.Z25"
    assert to_ironbeam_symbol("ZNH26") == "XCBT:ZN.H26"  # CBOT root
    assert to_ironbeam_symbol("CLN26") == "XNYM:CL.N26"  # NYMEX root
    # round-trips back to the Sibyl id
    for cid in ("MESM26", "ESZ25", "ZNH26", "M2KM26"):
        assert from_ironbeam_symbol(to_ironbeam_symbol(cid)) == cid


def test_m2k_root_disambiguates():
    # M2K contains an 'M' (a month code) and digits — the non-greedy root + the
    # month-code letter set must still split it as root=M2K, mc=M, yy=26.
    assert to_ironbeam_symbol("M2KM26") == "XCME:M2K.M26"


def test_unparseable_symbol_raises():
    with pytest.raises(ValueError):
        to_ironbeam_symbol("NOTAFUTURE")
    with pytest.raises(ValueError):
        from_ironbeam_symbol("garbage-no-colon")


def _order(side=Side.SELL, price_cents=528025, qty=2):
    return Order(
        order_id="", contract_id="MESM26", side=side, price_cents=price_cents, quantity=qty
    )


def test_order_to_body_converts_cents_to_dollars():
    body = order_to_body(_order(), account_id="513X")
    assert body["accountId"] == "513X"
    assert body["exchSym"] == "XCME:MES.M26"
    assert body["side"] == "SELL"
    assert body["quantity"] == 2
    assert body["orderType"] == "LIMIT"
    assert body["limitPrice"] == pytest.approx(5280.25)  # 528025 cents → dollars


def test_parse_order_uses_fallback_for_bare_ack():
    # a place ack that only echoes the orderId → fields come from the fallback
    o = parse_order({"orderId": "OID1", "status": "WORKING"}, fallback=_order())
    assert o.order_id == "OID1"
    assert o.contract_id == "MESM26"  # from fallback
    assert o.side == Side.SELL
    assert o.price_cents == 528025
    assert o.status == OrderStatus.OPEN  # WORKING → OPEN


def test_parse_order_from_full_payload():
    o = parse_order(
        {
            "orderId": "OID2",
            "exchSym": "XCME:ES.Z25",
            "side": "BUY",
            "limitPrice": 5300.5,
            "quantity": 1,
            "status": "FILLED",
            "filledQuantity": 1,
        }
    )
    assert o.contract_id == "ESZ25"
    assert o.side == Side.BUY
    assert o.price_cents == 530050
    assert o.status == OrderStatus.FILLED
    assert o.filled_quantity == 1


def test_parse_position_net_side_and_flat():
    long_pos = parse_position(
        {"exchSym": "XCME:MES.M26", "netQuantity": 3, "avgPrice": 5280.0}, multiplier=5
    )
    assert long_pos is not None
    assert long_pos.side == Side.BUY and long_pos.quantity == 3
    assert long_pos.avg_entry_cents == 528000 and long_pos.multiplier == 5
    short_pos = parse_position({"symbol": "XCME:ES.Z25", "net": -2, "avgPrice": 5300.0})
    assert short_pos is not None and short_pos.side == Side.SELL and short_pos.quantity == 2
    assert parse_position({"netQuantity": 0}) is None  # flat → None


def test_parse_fill_and_balance_and_quote():
    f = parse_fill(
        {
            "fillId": "F1",
            "orderId": "O1",
            "exchSym": "XCME:MES.M26",
            "side": "SELL",
            "price": 5281.0,
            "quantity": 1,
        }
    )
    assert f.contract_id == "MESM26" and f.price_cents == 528100 and f.side == Side.SELL
    assert balance_cents_from({"netLiquidity": 12345.67}) == 1234567
    assert balance_cents_from({"cashBalance": 100.0}) == 10000  # fallback chain
    md = parse_quote({"bid": 5280.0, "ask": 5280.5, "last": 5280.25, "volume": 1000}, "MESM26")
    assert (
        md.yes_bid_cents == 528000 and md.yes_ask_cents == 528050 and md.last_price_cents == 528025
    )

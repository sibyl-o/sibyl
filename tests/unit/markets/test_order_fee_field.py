from sibyl.markets.base import Order, OrderType, Side


def _order() -> Order:
    return Order(
        order_id="o1",
        contract_id="KXBTC-26JUN2111-B63950",
        side=Side.YES,
        quantity=10,
        price_cents=50,
        order_type=OrderType.LIMIT,
    )


def test_order_fee_cents_defaults_zero_and_is_settable():
    o = _order()
    assert o.fee_cents == 0
    o.fee_cents += 17
    assert o.fee_cents == 17

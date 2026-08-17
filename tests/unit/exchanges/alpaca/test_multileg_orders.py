"""Multi-leg options orders — the capability whose absence voided the campaign.

MEASURED 2026-08-17. `order_class` was hardcoded to `"simple"` and the string
`mleg` appeared nowhere in ~1270 source modules, so **the system could not
submit a multi-leg options order at all**. Every one of the 163 orders it has
ever placed was single-leg.

That is not a missing convenience. Nine of the eleven ADR-023 Phase-4 campaign
arms name multi-leg structures (butterfly, iron_condor, straddle, strangle,
calendar, ratio_spread, collar, risk_reversal, dispersion), so they were
**unsubmittable by construction** — a fleet that had started perfectly would
still have produced nothing from them.

The tenth is worse. `butterfly` placed 52 orders, all single-leg, 51 buys to 1
sell, repeatedly re-buying the SAME contract hours apart (ABBV260731P00250000
at 14:47, 23:00 and 23:41 on 2026-07-08), no two orders sharing a timestamp. It
was never trading a butterfly — a butterfly's risk is defined, and what it
actually held was accumulating naked long premium. That is why its NAV decayed
to zero in 8 days and it was killed.

It also matters for sizing. On a $10k sleeve at the 10% cap ($1,000 max risk),
a defined-risk vertical spread fits easily (width x 100 - credit) while the
single-leg alternatives do not work: a short option has undefined risk and a
long option is a pure premium-decay bet. **The only structures that both fit
the sleeve and express a credible hypothesis are multi-leg**, so this gap sat
directly on the path to registering any Wave-3b member.

Alpaca's contract for these (POST /v2/orders): `order_class: "mleg"`, NO
top-level `symbol`, `legs[]` each carrying symbol/ratio_qty/side, and
`limit_price` as the NET debit or credit for the package.
"""

from __future__ import annotations

import json

import pytest

from sibyl.exchanges.alpaca.client import OptionLeg
from sibyl.markets.base import Order, Side

from .test_options_api import _make_client, _mock_response


def _mleg_response(**over) -> dict:
    base = {
        "id": "mleg-order-1",
        "client_order_id": "cid-1",
        "symbol": "",
        "side": "buy",
        "type": "limit",
        "qty": "1",
        "filled_qty": "0",
        "status": "new",
        "created_at": "2026-08-17T14:00:00Z",
        "order_class": "mleg",
    }
    base.update(over)
    return base


def _spread() -> list[OptionLeg]:
    """A $5-wide SPY put credit spread: sell the 840, buy the 835."""
    return [
        OptionLeg(symbol="SPY260918P00840000", side=Side.SELL, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00835000", side=Side.BUY, ratio_qty=1),
    ]


# --- the wire contract ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_two_leg_order_uses_order_class_mleg_and_carries_both_legs() -> None:
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(
        legs=_spread(), qty=1, net_price_cents=-150, side=Side.SELL
    )
    body = json.loads(transport.requests[0].content)
    assert body["order_class"] == "mleg"
    assert [leg["symbol"] for leg in body["legs"]] == [
        "SPY260918P00840000",
        "SPY260918P00835000",
    ]
    assert [leg["side"] for leg in body["legs"]] == ["sell", "buy"]
    assert [leg["ratio_qty"] for leg in body["legs"]] == ["1", "1"]


@pytest.mark.asyncio
async def test_an_mleg_order_carries_NO_top_level_symbol() -> None:
    """Alpaca rejects a top-level symbol on an mleg order — the legs own the
    symbols. Copying the single-leg body shape is the obvious wrong first
    guess, so it is pinned."""
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(
        legs=_spread(), qty=1, net_price_cents=-150, side=Side.SELL
    )
    body = json.loads(transport.requests[0].content)
    assert "symbol" not in body


@pytest.mark.asyncio
async def test_the_limit_price_is_the_NET_package_price_in_dollars() -> None:
    """150c net CREDIT -> "-1.5". Alpaca reports and accepts a net credit as a
    NEGATIVE package price - proven by its own fill record (see the module
    docstring). Money is integer cents inside; the conversion is once, at the
    wire."""
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(
        legs=_spread(), qty=1, net_price_cents=-150, side=Side.SELL
    )
    body = json.loads(transport.requests[0].content)
    assert body["limit_price"] == "-1.5"
    assert body["type"] == "limit"
    assert body["qty"] == "1"


@pytest.mark.asyncio
async def test_the_returned_order_carries_the_exchange_id_and_a_joined_contract_id() -> None:
    """The two-ID lesson from the 2026-08-17 live smoke trade: polling the
    CLIENT id 404s. The exchange id must survive onto the returned Order."""
    client, _ = _make_client(
        responses={
            "POST /v2/orders": _mock_response(
                json_data=_mleg_response(id="srv-77", client_order_id="cid-9")
            )
        }
    )
    order = await client.place_multileg_options_order(
        legs=_spread(), qty=1, net_price_cents=-150, side=Side.SELL, order_id="cid-9"
    )
    assert isinstance(order, Order)
    assert order.exchange_order_id == "srv-77"
    assert order.order_id == "cid-9"
    # SORTED, not call order — see test_contract_id_is_leg_order_INDEPENDENT.
    assert order.contract_id == "SPY260918P00835000+SPY260918P00840000"
    # Magnitude on the domain type, direction in `side`; the sign is a wire detail.
    assert order.price_cents == 150
    assert order.side is Side.SELL


@pytest.mark.asyncio
async def test_a_client_order_id_is_forwarded_when_given() -> None:
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(
        legs=_spread(), qty=1, net_price_cents=-150, side=Side.SELL, order_id="my-cid"
    )
    assert json.loads(transport.requests[0].content)["client_order_id"] == "my-cid"


@pytest.mark.asyncio
async def test_ratio_quantities_are_preserved_for_a_ratio_structure() -> None:
    """A 1x2 ratio spread and a butterfly both depend on unequal leg ratios.
    Flattening every ratio to 1 would silently change the position's risk."""
    legs = [
        OptionLeg(symbol="SPY260918P00840000", side=Side.BUY, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00830000", side=Side.SELL, ratio_qty=2),
    ]
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(legs=legs, qty=1, net_price_cents=25, side=Side.BUY)
    body = json.loads(transport.requests[0].content)
    assert [leg["ratio_qty"] for leg in body["legs"]] == ["1", "2"]


@pytest.mark.asyncio
async def test_a_four_leg_iron_condor_is_accepted() -> None:
    """Alpaca's mleg ceiling is 4 legs, which is exactly an iron condor —
    one of the campaign arms that could never be submitted."""
    legs = [
        OptionLeg(symbol="SPY260918P00830000", side=Side.BUY, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00840000", side=Side.SELL, ratio_qty=1),
        OptionLeg(symbol="SPY260918C00860000", side=Side.SELL, ratio_qty=1),
        OptionLeg(symbol="SPY260918C00870000", side=Side.BUY, ratio_qty=1),
    ]
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(
        legs=legs, qty=1, net_price_cents=-200, side=Side.SELL
    )
    assert len(json.loads(transport.requests[0].content)["legs"]) == 4


# --- the sign convention, and what makes `side` load-bearing ----------------


@pytest.mark.asyncio
async def test_a_CREDIT_package_goes_out_NEGATIVE() -> None:
    """Settled by Alpaca's own fill record, not by reasoning.

    A live 752/747 put credit spread was submitted with a POSITIVE `0.34` and
    filled at `filled_avg_price = -0.52` (sold 752P @3.14, bought 747P @2.62 =
    0.52 credit received). Negative IS the net credit. The positive limit had
    therefore instructed "pay up to 34c", not "receive at least 34c" — an 86c
    swing in the wrong direction, and the reason it filled instantly.

    Four of seven review legs asserted this convention and one asserted the
    opposite; the broker settled it.
    """
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(
        legs=_spread(), qty=1, net_price_cents=-52, side=Side.SELL
    )
    assert json.loads(transport.requests[0].content)["limit_price"] == "-0.52"


@pytest.mark.asyncio
async def test_a_DEBIT_package_goes_out_POSITIVE() -> None:
    legs = [
        OptionLeg(symbol="SPY260918P00840000", side=Side.BUY, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00835000", side=Side.SELL, ratio_qty=1),
    ]
    client, transport = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    await client.place_multileg_options_order(legs=legs, qty=1, net_price_cents=120, side=Side.BUY)
    assert json.loads(transport.requests[0].content)["limit_price"] == "1.2"


@pytest.mark.asyncio
async def test_SELLING_a_package_for_a_DEBIT_is_refused() -> None:
    """`side` was previously decorative — caller-supplied, used only to label the
    returned Order, never checked against anything. All seven review legs
    flagged that a desync silently writes an inverted position record.

    Cross-checking it against the price SIGN makes it load-bearing: selling a
    package means collecting a credit, so a positive (debit) net price with
    Side.SELL is a contradiction, and it is exactly the contradiction the live
    order actually contained.
    """
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="credit|negative"):
        await client.place_multileg_options_order(
            legs=_spread(), qty=1, net_price_cents=52, side=Side.SELL
        )


@pytest.mark.asyncio
async def test_BUYING_a_package_for_a_CREDIT_is_refused() -> None:
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="debit|positive"):
        await client.place_multileg_options_order(
            legs=_spread(), qty=1, net_price_cents=-52, side=Side.BUY
        )


@pytest.mark.asyncio
async def test_a_ZERO_net_price_is_refused() -> None:
    """Zero is neither a credit nor a debit, so it cannot be checked against
    `side` at all — and a free package is a pricing bug, not an order."""
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="zero|non-zero"):
        await client.place_multileg_options_order(
            legs=_spread(), qty=1, net_price_cents=0, side=Side.SELL
        )


@pytest.mark.asyncio
async def test_the_2026_08_17_live_order_would_now_be_REFUSED() -> None:
    """Regression pin on the real defect: SELL with a positive 34c."""
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError):
        await client.place_multileg_options_order(
            legs=[
                OptionLeg(symbol="SPY260911P00752000", side=Side.SELL, ratio_qty=1),
                OptionLeg(symbol="SPY260911P00747000", side=Side.BUY, ratio_qty=1),
            ],
            qty=1,
            net_price_cents=34,
            side=Side.SELL,
        )


@pytest.mark.asyncio
async def test_contract_id_is_leg_order_INDEPENDENT() -> None:
    """One review leg (kimi) found this unprompted: joining symbols in call
    order gives `[A,B]` and `[B,A]` two different ids for the SAME package, so
    positions fragment instead of netting and two "different" contracts can be
    simultaneously long and short the identical spread."""
    a = [
        OptionLeg(symbol="SPY260918P00840000", side=Side.SELL, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00835000", side=Side.BUY, ratio_qty=1),
    ]
    b = [a[1], a[0]]
    client, _ = _make_client(
        responses={"POST /v2/orders": _mock_response(json_data=_mleg_response())}
    )
    o1 = await client.place_multileg_options_order(
        legs=a, qty=1, net_price_cents=-52, side=Side.SELL
    )
    o2 = await client.place_multileg_options_order(
        legs=b, qty=1, net_price_cents=-52, side=Side.SELL
    )
    assert o1.contract_id == o2.contract_id


# --- refusals ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_ONE_leg_package_is_refused() -> None:
    """A single leg is not a multi-leg order — it must go through
    place_options_order so it gets that path's sizing and logging."""
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="2"):
        await client.place_multileg_options_order(
            legs=[OptionLeg(symbol="SPY260918P00840000", side=Side.BUY, ratio_qty=1)],
            qty=1,
            net_price_cents=100,
            side=Side.BUY,
        )


@pytest.mark.asyncio
async def test_MORE_than_four_legs_is_refused_before_the_wire() -> None:
    """Alpaca caps mleg at 4. Refusing locally turns a confusing broker
    rejection into a clear one, and costs nothing."""
    legs = [OptionLeg(symbol=f"SPY260918P0083{i}000", side=Side.BUY, ratio_qty=1) for i in range(5)]
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="4"):
        await client.place_multileg_options_order(
            legs=legs, qty=1, net_price_cents=100, side=Side.BUY
        )


@pytest.mark.asyncio
async def test_a_non_positive_ratio_is_refused() -> None:
    """A zero-ratio leg silently drops that leg's risk from the package while
    the caller still believes it is hedged."""
    legs = [
        OptionLeg(symbol="SPY260918P00840000", side=Side.SELL, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00835000", side=Side.BUY, ratio_qty=0),
    ]
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="ratio"):
        await client.place_multileg_options_order(
            legs=legs, qty=1, net_price_cents=-100, side=Side.SELL
        )


@pytest.mark.asyncio
async def test_a_non_positive_quantity_is_refused() -> None:
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="qty"):
        await client.place_multileg_options_order(
            legs=_spread(), qty=0, net_price_cents=-100, side=Side.SELL
        )


@pytest.mark.asyncio
async def test_duplicate_leg_symbols_are_refused() -> None:
    """Two legs on one symbol is how `butterfly` actually behaved — it re-bought
    ABBV260731P00250000 three times in one day. Inside a package it is either a
    typo or a net position the caller has not reasoned about."""
    legs = [
        OptionLeg(symbol="SPY260918P00840000", side=Side.SELL, ratio_qty=1),
        OptionLeg(symbol="SPY260918P00840000", side=Side.BUY, ratio_qty=1),
    ]
    client, _ = _make_client(responses={})
    with pytest.raises(ValueError, match="duplicate"):
        await client.place_multileg_options_order(
            legs=legs, qty=1, net_price_cents=-100, side=Side.SELL
        )

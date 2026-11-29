"""The Kalshi client reads the venue's fixed-point fields (#2473 PR-1).

Kalshi removed every integer cents and integer count field from its REST and WS payloads
on 2026-03-12 (changelog: "Legacy integer count fields (with ``_fp`` equivalents) and
integer cents price fields (with ``_dollars`` equivalents) will be removed from all REST
and WebSocket response payloads on March 12, 2026"). Prices now arrive only as
``*_dollars`` strings and counts only as ``*_fp`` strings.

Fixtures (``tests/fixtures/kalshi/PROVENANCE.md``):
- ``venue_20261002T211721Z/``: VENUE BYTES, captured from gmk at 2026-10-02 21:17:21Z.
- ``spec_shaped/``: SPEC-SHAPED, NOT VENUE BYTES (the account holds nothing): the
  asyncapi's own examples for WS frames, and REST bodies built from openapi's required
  fields.

New names (``KalshiPayloadError``, ``dollars_to_cents``) are imported inside the tests that
need them, so every behavioural test here fails on its ASSERTION against the old parsers,
not on an import.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from decimal import ROUND_CEILING
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from sibyl.exchanges.kalshi.schemas import (
    parse_contract,
    parse_fill,
    parse_market_data,
    parse_market_listing,
    parse_order,
    parse_orderbook,
    parse_position,
    parse_ticker_message,
)
from sibyl.markets.base import OrderStatus, Side

REPO = Path(__file__).resolve().parents[4]
VENUE = REPO / "tests" / "fixtures" / "kalshi" / "venue_20261002T211721Z"
SPEC = REPO / "tests" / "fixtures" / "kalshi" / "spec_shaped"
TICKER = "KXHIGHNY-26OCT03-T75"


def _venue(name: str) -> Any:
    return json.loads((VENUE / name).read_text())


def _spec(name: str) -> Any:
    return json.loads((SPEC / name).read_text())


def _market() -> dict[str, Any]:
    """The venue's own market record (a deep copy per call)."""
    return _venue("market_single.json")["market"]


def _error() -> type[Exception]:
    from sibyl.exchanges.kalshi.schemas import KalshiPayloadError

    return KalshiPayloadError


# ══ Prices: one Decimal conversion, ROUND_HALF_UP, never int(float(x) * 100) ══════════════

#: int(float("0.2900") * 100) == 28: the float conversion read these one cent LOW.
_FLOAT_LOW = sorted(c for c in range(1, 100) if int(float(f"{c / 100:.4f}") * 100) != c)


def test_the_float_conversion_this_replaces_read_some_whole_cents_one_low():
    # The control the rounding tests rest on: the old expression is wrong at real prices,
    # so a test that passes with it cannot be testing the conversion.
    assert _FLOAT_LOW == [29, 57, 58]


@pytest.mark.parametrize("dp", [2, 4, 6])
def test_the_listing_prices_keep_the_legacy_conversion_until_look_1(dp):
    # tau's carve-out (#2473): parse_market_listing's three price fields keep
    # int(float(x) * 100) through weather v3 look-1, because the challenger family reads
    # logit(mid_yes) from the quotes they install. PR-1b flips this pin to exact.
    for field in ("yes_bid", "yes_ask", "last_price"):
        got = {}
        for c in range(1, 100):
            market = _market()
            market[f"{field}_dollars"] = f"{c / 100:.{dp}f}"
            got[c] = parse_market_listing(market)[field]
        low = sorted(c for c in got if got[c] != c)
        assert low == [29, 57, 58], (field, dp)
        assert [got[c] for c in low] == [28, 56, 57], (field, dp)


def _main_listing_price(data: dict, field: str) -> object:
    """origin/main f5bb9b4a2 schemas.parse_market_listing, its price block, verbatim."""
    val = data.get(field, 0)
    if val == 0 and f"{field}_dollars" in data:
        try:
            val = int(float(data[f"{field}_dollars"]) * 100)
        except (ValueError, TypeError):
            pass
    return val


def test_the_legacy_listing_price_is_byte_identical_to_main():
    from sibyl.exchanges.kalshi.schemas import legacy_listing_price_cents

    cases: list[dict] = [{}, {"yes_bid": 54}, {"yes_bid": 0, "yes_bid_dollars": "0.2900"}]
    cases += [{"yes_bid_dollars": v} for v in ("", "abc", None, "NaN", "0.0150", "1.0000")]
    cases += [{"yes_bid_dollars": f"{c / 100:.{dp}f}"} for c in range(0, 101) for dp in (2, 4, 6)]
    cases += [{"yes_bid": 33, "yes_bid_dollars": "0.9900"}]
    # G03: the integer key present but falsy: main read it as the value, not as 0.
    cases += [{"yes_bid": v, "yes_bid_dollars": "0.2900"} for v in (None, "", False, 0.0)]
    for case in cases:
        got = legacy_listing_price_cents(case, "yes_bid")
        want = _main_listing_price(case, "yes_bid")
        assert (got, type(got)) == (want, type(want)), case


@pytest.mark.parametrize("dp", [2, 4, 6])
def test_every_whole_cent_price_reads_exactly_through_the_helper(dp):
    from sibyl.exchanges.kalshi.schemas import dollars_to_cents

    got = {c: dollars_to_cents(f"{c / 100:.{dp}f}", field="x") for c in range(1, 100)}
    assert got == {c: c for c in range(1, 100)}


@pytest.mark.parametrize(
    ("raw", "cents"),
    [("0.0150", 2), ("0.0149", 1), ("0.005", 1), ("0.004999", 0), ("0.995000", 100), ("0", 0)],
)
def test_a_sub_cent_price_rounds_half_up_never_floors(raw, cents):
    from sibyl.exchanges.kalshi.schemas import dollars_to_cents

    assert dollars_to_cents(raw, field="x") == cents


def test_a_fee_rounds_up_so_a_sub_cent_fee_is_never_dropped():
    from sibyl.exchanges.kalshi.schemas import dollars_to_cents

    assert dollars_to_cents("0.001200", field="fee_cost", rounding=ROUND_CEILING) == 1
    assert dollars_to_cents("0.010000", field="fee_cost", rounding=ROUND_CEILING) == 1
    assert dollars_to_cents("0.000000", field="fee_cost", rounding=ROUND_CEILING) == 0


@pytest.mark.parametrize("raw", [None, "", "abc", "NaN", "Infinity", 0.29, 29])
def test_a_price_that_is_not_a_fixed_point_string_raises(raw):
    from sibyl.exchanges.kalshi.schemas import dollars_to_cents

    with pytest.raises(_error()):
        dollars_to_cents(raw, field="yes_bid_dollars")


# ══ The order book: orderbook_fp, sorted by price, never by array order ═══════════════════


def test_the_venue_book_parses_to_the_venues_own_touch():
    book = parse_orderbook(_venue("orderbook.json"), TICKER)
    assert (book.best_bid_cents, book.best_ask_cents) == (1, 2)
    assert (book.yes_bids[0].quantity, book.yes_asks[0].quantity) == (371, 28)


def test_the_venue_book_agrees_with_the_market_record_taken_in_the_same_capture():
    # Reality contact: two venue endpoints, one capture. The book's derived touch must be
    # the market's published touch, price AND size.
    book = parse_orderbook(_venue("orderbook.json"), TICKER)
    md = parse_market_data(_market())
    listing = parse_market_listing(_market())
    assert (book.best_bid_cents, book.best_ask_cents) == (md.yes_bid_cents, md.yes_ask_cents)
    assert (book.yes_bids[0].quantity, book.yes_asks[0].quantity) == (
        listing["yes_bid_size"],
        listing["yes_ask_size"],
    )


def test_book_levels_are_sorted_by_price_whatever_order_the_venue_sends():
    # The venue sends no_dollars ASCENDING (best NO bid last); the endpoint doc says "best to
    # worst". Neither order may decide the touch.
    raw = _venue("orderbook.json")
    no = raw["orderbook_fp"]["no_dollars"]
    assert [float(p) for p, _ in no] == sorted(float(p) for p, _ in no)
    flipped = {"orderbook_fp": {"yes_dollars": [], "no_dollars": list(reversed(no))}}
    for payload in (raw, flipped):
        asks = parse_orderbook(payload, TICKER).yes_asks
        assert [lv.price_cents for lv in asks] == sorted(lv.price_cents for lv in asks)
        assert asks[0].price_cents == 2
    bids = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.0300", "5.00"], ["0.0700", "1.00"]],
                "no_dollars": [],
            }
        },
        TICKER,
    ).yes_bids
    assert [lv.price_cents for lv in bids] == [7, 3]


def test_a_level_under_one_contract_keeps_its_price_with_quantity_0_on_both_sides():
    book = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "2.75"], ["0.4100", "0.40"]],
                "no_dollars": [["0.5500", "1.00"], ["0.5600", "0.40"]],
            }
        },
        TICKER,
    )
    # The 0.40-contract levels are the venue's best prices (Market.yes_bid_dollars counts
    # them), so they stay in the touch; their whole-contract quantity is 0, and 2.75 floors.
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_bids] == [(41, 0), (40, 2)]
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_asks] == [(44, 0), (45, 1)]


def test_a_dust_top_level_is_the_markets_published_touch():
    # Reality pin: the book's touch with a sub-contract top level equals the market
    # record's yes_bid/yes_ask for the same state.
    book = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "5.00"], ["0.4100", "0.40"]],
                "no_dollars": [["0.5600", "0.25"], ["0.5500", "3.00"]],
            }
        },
        TICKER,
    )
    market = dict(_market(), yes_bid_dollars="0.4100", yes_ask_dollars="0.4400")
    md = parse_market_data(market)
    assert (book.best_bid_cents, book.best_ask_cents) == (md.yes_bid_cents, md.yes_ask_cents)


def test_sub_cent_levels_that_round_to_one_cent_are_summed():
    book = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.4040", "1.50"], ["0.4020", "1.50"]],
                "no_dollars": [],
            }
        },
        TICKER,
    )
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_bids] == [(40, 3)]


def test_the_removed_book_shape_raises_instead_of_parsing_empty():
    with pytest.raises(_error()):
        parse_orderbook({"orderbook": {"yes": [[50, 100]], "no": [[45, 150]]}}, TICKER)


def test_an_empty_venue_book_is_an_empty_book():
    book = parse_orderbook({"orderbook_fp": {"yes_dollars": [], "no_dollars": []}}, TICKER)
    assert (book.yes_bids, book.yes_asks) == ([], [])


# ══ Market data, listing and contract: *_dollars prices, *_fp counts ══════════════════════


def test_market_data_reads_the_venue_record():
    md = parse_market_data(_market())
    assert md.contract_id == TICKER
    assert (md.last_price_cents, md.yes_bid_cents, md.yes_ask_cents) == (1, 1, 2)
    # volume_24h_fp "1918.24" and open_interest_fp "1359.24" floor to whole contracts.
    assert (md.volume_24h, md.open_interest) == (1918, 1359)


def test_market_data_takes_the_24h_volume_not_the_total():
    market = _market()
    market["volume_24h_fp"], market["volume_fp"] = "12.00", "900.00"
    assert parse_market_data(market).volume_24h == 12


def test_the_listing_reads_every_venue_market():
    for market in _venue("markets_open_kxhighny.json")["markets"]:
        got = parse_market_listing(market)
        assert got["yes_bid"] == _main_listing_price(market, "yes_bid")
        assert got["yes_ask"] == _main_listing_price(market, "yes_ask")
        assert got["volume"] == int(float(market["volume_fp"]))
        assert got["open_interest"] == int(float(market["open_interest_fp"]))


def test_the_contract_reads_the_venue_record():
    c = parse_contract(_market())
    assert (c.last_price_cents, c.volume, c.open_interest) == (1, 1918, 1359)


@pytest.mark.parametrize(
    "drop",
    [
        ("volume_24h_fp", "volume_fp"),
        ("open_interest_fp",),
        ("yes_bid_dollars",),
        ("yes_ask_dollars",),
        ("last_price_dollars",),
        ("ticker",),
    ],
)
def test_market_data_missing_every_field_for_a_value_raises(drop):
    market = _market()
    for key in drop:
        market.pop(key)
    with pytest.raises(_error()):
        parse_market_data(market)


@pytest.mark.parametrize(
    "drop",
    ["volume_fp", "open_interest_fp", "yes_bid_size_fp", "yes_ask_size_fp"],
)
def test_a_listing_count_that_is_absent_reads_none_never_0_never_a_raise(drop):
    # tau's ruling (#2473): weather discovery reads only the ticker from a listing, under
    # one except per series, so a count it never reads must not be able to skip a series.
    key = {
        "volume_fp": "volume",
        "open_interest_fp": "open_interest",
        "yes_bid_size_fp": "yes_bid_size",
        "yes_ask_size_fp": "yes_ask_size",
    }[drop]
    market = _market()
    market.pop(drop)
    got = parse_market_listing(market)
    assert got[key] is None
    assert got["ticker"] == TICKER


@pytest.mark.parametrize("bad", ["", "abc", "-1.00", "NaN"])
def test_a_listing_count_that_cannot_be_read_reads_none(bad):
    market = _market()
    market["volume_fp"] = bad
    got = parse_market_listing(market)
    assert (got["ticker"], got["volume"], got["open_interest"]) == (TICKER, None, 1359)


def test_a_listing_with_no_count_fields_keeps_its_ticker_and_prices():
    market = _market()
    for k in (
        "volume_fp",
        "volume_24h_fp",
        "open_interest_fp",
        "yes_bid_size_fp",
        "yes_ask_size_fp",
    ):
        market.pop(k)
    got = parse_market_listing(market)
    assert (got["ticker"], got["yes_bid"], got["yes_ask"]) == (TICKER, 1, 2)
    assert [got[k] for k in ("volume", "open_interest", "yes_bid_size", "yes_ask_size")] == [
        None
    ] * 4


def test_weather_discovery_returns_the_same_tickers_when_counts_are_absent(monkeypatch):
    # factory._discover_weather_contracts, driven: a markets page with no count fields
    # yields every ticker, as origin/main did (it read the absent counts as 0).
    from sibyl.cli import factory
    from sibyl.exchanges.kalshi import auth as kauth
    from sibyl.exchanges.kalshi import client as kclient

    page = dict(_venue("markets_open_kxhighny.json"), cursor="")
    for m in page["markets"]:
        for k in (
            "volume_fp",
            "volume_24h_fp",
            "open_interest_fp",
            "yes_bid_size_fp",
            "yes_ask_size_fp",
        ):
            m.pop(k, None)
    events = {"events": [{"event_ticker": "KXHIGHNY-26OCT03"}], "cursor": ""}
    # Discovery builds ONE client; build it before patching the class it would import.
    built = _client({"/events": events, "/markets": page})
    monkeypatch.setattr(kauth.KalshiAuth, "from_env", classmethod(lambda cls: MagicMock()))
    monkeypatch.setattr(kclient, "KalshiClient", lambda **kw: built)

    found = asyncio.run(factory._discover_weather_contracts())
    tickers = [m["ticker"] for m in page["markets"]]
    assert found == tickers * len(factory._WEATHER_SERIES)


@pytest.mark.parametrize(
    ("drop", "attr"),
    [
        ("last_price_dollars", "last_price_cents"),
        ("volume_fp", "volume"),
        ("open_interest_fp", "open_interest"),
    ],
)
def test_a_contract_field_the_settle_readers_never_read_is_none_when_absent(drop, attr):
    # #2473 K4: the settle readers that reach parse_contract read only `result`; a raise
    # on another field was swallowed as "pending" and could stall a settle.
    market = _market()
    market.pop(drop)
    contract = parse_contract(market)
    assert getattr(contract, attr) is None
    assert contract.contract_id == TICKER


def test_a_settled_market_without_price_or_counts_still_reads_its_result():
    market = dict(_market(), status="finalized", result="yes")
    for k in ("last_price_dollars", "volume_fp", "open_interest_fp", "volume_24h_fp"):
        market.pop(k)
    contract = parse_contract(market)
    assert (contract.result, contract.last_price_cents, contract.volume) == ("yes", None, None)


def test_the_removed_integer_fields_alone_raise():
    # The old parsers read these and nothing else; the venue sends none of them.
    legacy = {
        "ticker": TICKER,
        "last_price": 55,
        "yes_bid": 54,
        "yes_ask": 56,
        "volume": 1000,
        "open_interest": 500,
    }
    with pytest.raises(_error()):
        parse_market_data(legacy)


# ══ Positions: position_fp (signed) and market_exposure_dollars ═══════════════════════════


def test_positions_read_position_fp_and_exposure():
    rows = _spec("rest_positions.json")["market_positions"]
    yes, no = (parse_position(r) for r in rows)
    assert (yes.contract_id, yes.side, yes.quantity, yes.avg_entry_cents) == (
        TICKER,
        Side.YES,
        10,
        55,
    )
    # -5.00 is five NO contracts; $1.45 over 5 is 29c (a float-low cent).
    assert (no.side, no.quantity, no.avg_entry_cents) == (Side.NO, 5, 29)


def test_a_position_missing_position_fp_raises():
    row = dict(_spec("rest_positions.json")["market_positions"][0])
    row.pop("position_fp")
    with pytest.raises(_error()):
        parse_position(row)


def test_a_fractional_position_raises():
    # sibyl sends whole-contract orders only: a fraction on our own book is unexplained.
    row = dict(_spec("rest_positions.json")["market_positions"][0], position_fp="2.50")
    with pytest.raises(_error()):
        parse_position(row)


# ══ Orders and fills: *_dollars prices, *_fp counts, outcome_side ═════════════════════════


def test_a_resting_yes_order():
    o = parse_order(_spec("rest_order_resting_yes.json")["order"])
    assert (o.side, o.price_cents, o.quantity, o.filled_quantity, o.status) == (
        Side.YES,
        55,
        10,
        0,
        OrderStatus.OPEN,
    )
    assert (o.order_id, o.exchange_order_id) == (
        "my-order-1",
        "ee587a1c-8b87-4dcf-b721-9f6f790619fa",
    )


def test_an_executed_no_order_reads_its_no_price_and_fill_cost():
    o = parse_order(_spec("rest_order_executed_no.json")["order"])
    # no_price_dollars 0.2900 is 29 (int(float) read 28); $2.90 over 10 filled is 29.
    assert (o.side, o.price_cents, o.filled_quantity, o.avg_fill_price_cents, o.status) == (
        Side.NO,
        29,
        10,
        29,
        OrderStatus.FILLED,
    )


def test_a_rest_fill():
    (raw,) = _spec("rest_fills.json")["fills"]
    f = parse_fill(raw)
    # A NO fill at no_price_dollars 0.5700 x 7.00; fee 0.001200 rounds UP to 1c.
    assert (f.side, f.price_cents, f.quantity, f.fee_cents, f.contract_id) == (
        Side.NO,
        57,
        7,
        1,
        TICKER,
    )


@pytest.mark.parametrize(
    ("fields", "side"),
    [
        ({"outcome_side": "no", "book_side": "ask", "side": "yes"}, Side.NO),
        ({"book_side": "ask"}, Side.NO),
        ({"book_side": "bid"}, Side.YES),
        ({"side": "yes", "action": "buy"}, Side.YES),
        ({"side": "yes", "action": "sell"}, Side.NO),
        ({"side": "no"}, Side.NO),
    ],
)
def test_the_side_comes_from_outcome_side_then_book_side_then_the_deprecated_side(fields, side):
    raw = dict(_spec("rest_order_resting_yes.json")["order"])
    for k in ("outcome_side", "book_side", "side", "action"):
        raw.pop(k)
    raw.update(fields)
    assert parse_order(raw).side == side


def test_an_order_with_no_direction_raises():
    raw = dict(_spec("rest_order_resting_yes.json")["order"])
    for k in ("outcome_side", "book_side", "side", "action"):
        raw.pop(k)
    with pytest.raises(_error()):
        parse_order(raw)


def test_outcome_side_and_book_side_that_disagree_raise():
    raw = dict(_spec("rest_order_resting_yes.json")["order"], outcome_side="yes", book_side="ask")
    with pytest.raises(_error()):
        parse_order(raw)


@pytest.mark.parametrize(
    "drop", ["yes_price_dollars", "initial_count_fp", "fill_count_fp", "status"]
)
def test_an_order_missing_a_field_raises(drop):
    raw = dict(_spec("rest_order_resting_yes.json")["order"])
    raw.pop(drop)
    with pytest.raises(_error()):
        parse_order(raw)


@pytest.mark.parametrize("drop", ["yes_price_dollars", "count_fp", "fee_cost"])
def test_a_fill_missing_a_field_raises(drop):
    (raw,) = _spec("rest_fills.json")["fills"]
    raw.pop(drop)
    if drop == "yes_price_dollars":
        raw.pop("no_price_dollars")
    with pytest.raises(_error()):
        parse_fill(raw)


def test_a_fractional_fill_raises():
    (raw,) = _spec("rest_fills.json")["fills"]
    raw["count_fp"] = "3.50"
    with pytest.raises(_error()):
        parse_fill(raw)


# ══ WebSocket frames (the asyncapi's own examples) ═══════════════════════════════════════


def test_the_ws_ticker_frame():
    md = parse_ticker_message(_spec("ws_ticker.json")["msg"])
    assert (md.contract_id, md.last_price_cents, md.yes_bid_cents, md.yes_ask_cents) == (
        "FED-23DEC-T3.00",
        48,
        45,
        53,
    )
    # The WS ticker carries only the total volume_fp.
    assert (md.volume_24h, md.open_interest) == (33896, 20422)


def test_the_ws_fill_frame_prices_a_no_fill_from_its_yes_price():
    msg = _spec("ws_fill.json")["msg"]
    f = parse_fill(msg)
    assert (f.side, f.price_cents, f.quantity, f.fee_cents, f.fill_id) == (
        Side.YES,
        75,
        278,
        1,
        "d91bc706-ee49-470d-82d8-11418bda6fed",
    )
    no = parse_fill(dict(msg, outcome_side="no", book_side="ask", side="no"))
    assert no.price_cents == 25  # the WS fill carries yes_price_dollars only


def _ws(
    on_orderbook: list | None = None, on_fill: list | None = None, on_ticker: list | None = None
):
    from sibyl.exchanges.kalshi.websocket import KalshiWebSocket

    ws = KalshiWebSocket(auth=MagicMock(), demo=True)
    if on_orderbook is not None:
        ws.on_orderbook = on_orderbook.append
    if on_fill is not None:
        ws.on_fill = on_fill.append
    if on_ticker is not None:
        ws.on_ticker = on_ticker.append
    return ws


def test_the_ws_snapshot_frame_builds_the_book():
    # The handler's books are subscribed with use_yes_price=true, so the frame is the
    # YES-leg one (the asyncapi example's NO side as 1 - p: 0.46 x 20, 0.44 x 146).
    books: list = []
    ws = _ws(on_orderbook=books)
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert book is not None and books
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_bids] == [(22, 333), (8, 300)]
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_asks] == [(44, 146), (46, 20)]


def test_the_asyncapi_no_leg_example_on_a_no_leg_book_gives_the_same_asks():
    from sibyl.exchanges.kalshi.schemas import snapshot_levels
    from sibyl.exchanges.kalshi.websocket import LocalOrderBook

    book = LocalOrderBook(contract_id="FED-23DEC-T3.00", use_yes_price=False)
    book.apply_snapshot_levels(*snapshot_levels(_spec("ws_orderbook_snapshot.json")["msg"]), seq=2)
    asks = [(lv.price_cents, lv.quantity) for lv in book.to_orderbook().yes_asks]
    assert asks == [(44, 146), (46, 20)]


def test_a_subscribed_book_carries_the_convention_its_subscribe_sent():
    # W12: the production order is subscribe (which pre-creates the book) THEN the snapshot.
    sent: list[dict] = []

    class _Sock:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    ws = _ws(on_orderbook=[])
    ws._ws = _Sock()
    asyncio.run(ws.subscribe_orderbooks(["FED-23DEC-T3.00"]))
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
    (cmd,) = sent
    assert ws._orderbooks["FED-23DEC-T3.00"].use_yes_price is cmd["params"]["use_yes_price"]
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_asks] == [(44, 146), (46, 20)]


def test_the_ws_delta_frame_applies_price_dollars_and_delta_fp():
    ws = _ws(on_orderbook=[])
    snap = _spec("ws_orderbook_snapshot_yes_leg.json")
    snap["msg"]["yes_dollars_fp"].append(["0.9600", "100.00"])
    ws._handle_message(json.dumps(snap))
    ws._handle_message(json.dumps(_spec("ws_orderbook_delta.json")))  # yes 0.9600 delta -54.00
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert book is not None
    assert (book.yes_bids[0].price_cents, book.yes_bids[0].quantity) == (96, 46)


@pytest.mark.parametrize("side", ["yes_dollars_fp", "no_dollars_fp"])
def test_a_snapshot_side_that_is_absent_is_empty(side):
    # W02: "This key will not exist if there are no Yes offers" (and the same for No).
    ws = _ws(on_orderbook=[])
    snap = _spec("ws_orderbook_snapshot_yes_leg.json")
    del snap["msg"][side]
    ws._handle_message(json.dumps(snap))
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert book is not None
    if side == "yes_dollars_fp":
        assert book.yes_bids == [] and len(book.yes_asks) == 2
    else:
        assert book.yes_asks == [] and len(book.yes_bids) == 2


def test_a_snapshot_in_the_removed_shape_leaves_no_book():
    # W16: after a valid snapshot (the production order), so a stale book cannot survive.
    ws = _ws(on_orderbook=[])
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
    assert ws.get_orderbook("FED-23DEC-T3.00") is not None
    ws._handle_message(
        json.dumps(
            {
                "type": "orderbook_snapshot",
                "sid": 2,
                "seq": 2,
                "msg": {"market_ticker": "FED-23DEC-T3.00", "yes": [[8, 300]], "no": [[54, 20]]},
            }
        )
    )
    assert ws.get_orderbook("FED-23DEC-T3.00") is None


def test_a_malformed_delta_drops_the_book_instead_of_corrupting_it():
    ws = _ws(on_orderbook=[])
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
    bad = _spec("ws_orderbook_delta.json")
    del bad["msg"]["delta_fp"]
    ws._handle_message(json.dumps(bad))
    assert ws.get_orderbook("FED-23DEC-T3.00") is None


def test_the_ws_fill_frame_reaches_the_callback():
    fills: list = []
    ws = _ws(on_fill=fills)
    ws._handle_message(json.dumps(_spec("ws_fill.json")))
    assert [(f.price_cents, f.quantity) for f in fills] == [(75, 278)]


def test_the_orderbook_subscribe_pins_use_yes_price():
    from sibyl.exchanges.kalshi import websocket as kws

    sent: list[dict] = []

    class _Sock:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    ws = _ws()
    ws._ws = _Sock()
    asyncio.run(ws.subscribe_orderbooks(["FED-23DEC-T3.00"]))
    asyncio.run(ws.subscribe_tickers(["FED-23DEC-T3.00"]))
    book_cmd = next(m for m in sent if m["params"]["channels"] == ["orderbook_delta"])
    assert book_cmd["params"]["use_yes_price"] is kws.USE_YES_PRICE
    # TRUE: false will stop toggling the legacy no-leg pricing (asyncapi.yaml:2427-2431).
    assert kws.USE_YES_PRICE is True
    ticker_cmd = next(m for m in sent if m["params"]["channels"] != ["orderbook_delta"])
    assert "use_yes_price" not in ticker_cmd["params"]  # "Orderbook channel only"


def test_a_book_in_yes_leg_pricing_does_not_invert_the_no_side():
    # The flag's announced end state: no-side levels arrive in YES-leg pricing. The book
    # must branch on the convention, so flipping the pin cannot double-invert NO prices.
    from sibyl.exchanges.kalshi.websocket import LocalOrderBook

    no_leg = LocalOrderBook(contract_id="X", use_yes_price=False)
    yes_leg = LocalOrderBook(contract_id="X", use_yes_price=True)
    for book, no_price in ((no_leg, "0.5600"), (yes_leg, "0.4400")):
        book.apply_delta({"side": "no", "price_dollars": no_price, "delta_fp": "10.00"}, seq=1)
        assert book.to_orderbook().best_ask_cents == 44


# ══ Consumers, driven ═════════════════════════════════════════════════════════════════════


class _Routes(httpx.AsyncBaseTransport):
    """Answers each path with its JSON; anything else is a 404 (fail closed)."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.seen: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/trade-api/v2", 1)[-1]
        self.seen.append(path)
        if path in self.routes:
            return httpx.Response(200, json=self.routes[path], request=request)
        return httpx.Response(404, json={"error": {"message": "no route"}}, request=request)


def _client(routes: dict[str, Any]):
    from sibyl.exchanges.kalshi.client import KalshiClient, KalshiClientConfig

    client = KalshiClient(auth=MagicMock(), demo=True, config=KalshiClientConfig(max_retries=1))
    client._http = httpx.AsyncClient(
        base_url="https://demo-api.kalshi.co/trade-api/v2", transport=_Routes(routes)
    )
    return client


def _market_routes() -> dict[str, Any]:
    return {
        f"/markets/{TICKER}": _venue("market_single.json"),
        f"/markets/{TICKER}/orderbook": _venue("orderbook.json"),
    }


def test_the_client_book_is_the_venue_touch_the_factory_price_sync_reads():
    # cli/factory.py _sync_prices: get_orderbook, and only when the book has no two-sided
    # touch does it fall back to the last trade. With the old parser every book was empty.
    async def run():
        client = _client(_market_routes())
        try:
            return await client.get_orderbook(TICKER), await client.get_market_data(TICKER)
        finally:
            await client.close()

    book, md = asyncio.run(run())
    assert book.best_bid_cents and book.best_ask_cents
    assert (book.best_bid_cents, book.best_ask_cents) == (1, 2)
    assert (md.volume_24h, md.open_interest) == (1918, 1359)


def test_the_quote_feed_installs_the_venues_touch():
    from sibyl.execution.quote_feed import _fetch_public_quote

    class _Http:
        async def get(self, url: str, timeout: float) -> httpx.Response:
            assert url.endswith(f"/markets/{TICKER}")
            return httpx.Response(200, json=_venue("market_single.json"))

    assert asyncio.run(_fetch_public_quote(_Http(), TICKER)) == (1, 2)


def _quote(body: dict) -> tuple[int, int] | None:
    from sibyl.execution.quote_feed import _fetch_public_quote

    class _Http:
        async def get(self, url: str, timeout: float) -> httpx.Response:
            return httpx.Response(200, json=body)

    return asyncio.run(_fetch_public_quote(_Http(), TICKER))


def test_the_quote_feed_keeps_the_legacy_price_conversion_until_look_1():
    # The weather quote path is byte-identical to origin/main through look-1 (#2473 carve-out).
    body = _venue("market_single.json")
    body["market"]["yes_bid_dollars"], body["market"]["yes_ask_dollars"] = "0.2900", "0.5800"
    assert _quote(body) == (28, 57)


@pytest.mark.parametrize(
    "drop", ["volume_fp", "open_interest_fp", "yes_bid_size_fp", "volume_24h_fp"]
)
def test_a_quote_never_hinges_on_a_count_field(drop):
    # The quote reads only the listing's two price fields, so it depends on nothing else in
    # the listing; a missing count leaves the quote as it was on origin/main. (The listing's
    # counts read None now, so the whole-listing parse would give the same quote here: this
    # pins the outcome, not the isolation.)
    body = _venue("market_single.json")
    del body["market"][drop]
    assert _quote(body) == (1, 2)


def test_a_quote_with_no_price_field_is_no_quote_as_on_main():
    body = _venue("market_single.json")
    del body["market"]["yes_bid_dollars"]
    assert _quote(body) is None


def _edge_scanner():
    path = REPO / "scripts" / "edge_scanner_service.py"
    spec = importlib.util.spec_from_file_location("edge_scanner_service_fp", str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["edge_scanner_service_fp"] = mod
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod.EdgeScannerService


def test_the_edge_scanner_reports_the_venues_volume():
    svc = _edge_scanner()({"trader": {"auto_discover_contracts": False}})

    async def run():
        svc._client = _client(_market_routes())
        try:
            return await svc._fetch_market(TICKER)
        finally:
            await svc._client.close()

    got = asyncio.run(run())
    assert got is not None
    assert (got["yes_bid"], got["yes_ask"], got["volume"], got["open_interest"]) == (
        1,
        2,
        1918,
        1359,
    )


def test_the_positions_reconciler_books_the_accounts_positions():
    from sibyl.positions.reconcilers.kalshi import KalshiReconciler

    routes = {"/portfolio/positions": _spec("rest_positions.json"), **_market_routes()}
    routes["/markets/KXHIGHNY-26OCT03-B74.5"] = _venue("market_single.json")
    ledger = MagicMock()
    ledger.upsert.return_value = 0
    rec = KalshiReconciler(ledger=ledger, client=_client(routes))
    result = rec.reconcile()
    assert result.errors == []
    booked = sorted(
        (
            c.kwargs["contract_id"],
            c.kwargs["side"],
            c.kwargs["local_qty"],
            c.kwargs["local_basis_cents"],
        )
        for c in ledger.upsert.call_args_list
    )
    assert booked == [("KXHIGHNY-26OCT03-B74.5", "NO", 5, 145), (TICKER, "YES", 10, 550)]
    # Each row is marked from the venue's touch (YES mid 1.5c), not left unmarked.
    marks = sorted(
        (c.kwargs["side"], c.kwargs["mark_cents"]) for c in ledger.apply_mark.call_args_list
    )
    assert marks == [("NO", 98), ("YES", 2)]


def test_the_weather_scanner_reads_the_venues_touch_through_the_client():
    from sibyl.domains.weather.market_scanner import WeatherMarketScanner

    # One page: the capture's own cursor names a next page this transport does not serve.
    page = dict(_venue("markets_open_kxhighny.json"), cursor="")

    async def run():
        client = _client({"/markets": page})
        try:
            markets = await client.get_markets(event_ticker="KXHIGHNY-26OCT03", status="open")
        finally:
            await client.close()
        scanner = WeatherMarketScanner(client)
        return markets, [scanner._parse_market(m) for m in markets]

    markets, results = asyncio.run(run())
    venue = _venue("markets_open_kxhighny.json")["markets"]
    assert [r.yes_bid for r in results if r] == [_main_listing_price(m, "yes_bid") for m in venue]
    assert all(r is not None and r.yes_bid is not None and r.volume > 0 for r in results)


class _Meta:
    """A parsed sports contract the opportunity scorers accept (stub parser output)."""

    def __init__(self, ticker: str, contract_type: str) -> None:
        self.raw_id = ticker
        self.contract_type = contract_type
        self.extra: dict[str, Any] = {}


class _Parser:
    def __init__(self, contract_type: str) -> None:
        self.contract_type = contract_type

    def can_handle(self, ticker: str) -> bool:
        return True

    def parse(self, ticker: str) -> _Meta:
        return _Meta(ticker, self.contract_type)


def test_the_mlb_opportunity_reports_the_venues_volume():
    from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner

    scanner = MLBOpportunityScanner()
    # A futures contract scores on the uniform prior: no model, no database.
    scanner._parser = _Parser("world_series")  # type: ignore[assignment]
    opp = scanner._score_one(_market(), {}, {})
    assert opp is not None and opp.volume == 1918


def test_the_nfl_opportunity_reports_the_venues_volume():
    from sibyl.monitoring.opportunities.nfl import NFLOpportunityScanner

    scanner = NFLOpportunityScanner()
    scanner._parser = _Parser("win")  # type: ignore[assignment]
    scanner._model = None
    opp = scanner._score_one(_market(), {})
    assert opp is not None and opp.volume == 1918


def test_the_nhl_scan_reports_the_venues_volume(monkeypatch):
    from sibyl.monitoring.opportunities import nhl

    page = dict(_venue("markets_open_kxhighny.json"), cursor="")
    real = httpx.AsyncClient

    def _client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = _Routes({"/markets": page})
        kwargs.setdefault("base_url", "https://api.elections.kalshi.com")
        return real(*args, **kwargs)

    monkeypatch.setattr(nhl.httpx, "AsyncClient", _client_factory)
    results = asyncio.run(nhl.NHLOpportunityScanner()._fetch_open_kalshi_markets())
    venue = {m["ticker"]: m for m in page["markets"]}
    assert results and {r.ticker for r in results} == set(venue)
    assert all(r.volume == int(float(venue[r.ticker]["volume_fp"])) for r in results)


@pytest.mark.parametrize("domain", ["mlb", "nfl"])
def test_a_sports_market_without_volume_fp_raises_instead_of_reading_0(domain):
    # The aggregator (opportunities/snapshot.py) catches a domain's scan() error and shows
    # it: a missing venue field surfaces there instead of reading as volume 0.
    from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner
    from sibyl.monitoring.opportunities.nfl import NFLOpportunityScanner

    market = _market()
    market.pop("volume_fp")
    if domain == "mlb":
        mlb = MLBOpportunityScanner()
        mlb._parser = _Parser("world_series")  # type: ignore[assignment]
        with pytest.raises(_error()):
            mlb._score_one(market, {}, {})
    else:
        nfl = NFLOpportunityScanner()
        nfl._parser = _Parser("win")  # type: ignore[assignment]
        nfl._model = None
        with pytest.raises(_error()):
            nfl._score_one(market, {})


def test_the_venues_empty_account_has_no_positions():
    # Venue bytes: the account held nothing at the capture (market_positions: []).
    async def run():
        client = _client({"/portfolio/positions": _venue("positions.json")})
        try:
            return await client.get_positions()
        finally:
            await client.close()

    assert asyncio.run(run()) == []


@pytest.mark.parametrize(
    ("path", "method"),
    [("/portfolio/positions", "get_positions"), ("/portfolio/fills", "get_fills")],
)
def test_a_portfolio_body_without_its_list_raises_instead_of_reading_empty(path, method):
    async def run():
        client = _client({path: {"cursor": ""}})
        try:
            return await getattr(client, method)()
        finally:
            await client.close()

    with pytest.raises(_error()):
        asyncio.run(run())


def test_an_average_fill_price_rounds_half_up():
    # $0.20 over 3 contracts is 6.67c: half up is 7 (floor would say 6).
    raw = dict(
        _spec("rest_order_executed_no.json")["order"],
        initial_count_fp="3.00",
        fill_count_fp="3.00",
        taker_fill_cost_dollars="0.2000",
        maker_fill_cost_dollars="0.0000",
    )
    assert parse_order(raw).avg_fill_price_cents == 7


def test_an_average_entry_rounds_half_up():
    row = _position_row(position_fp="3.00", market_exposure_dollars="0.2000")
    assert parse_position(row).avg_entry_cents == 7


def _position_row(**over: Any) -> dict[str, Any]:
    return dict(_spec("rest_positions.json")["market_positions"][0], **over)


def test_a_negative_market_count_raises():
    market = _market()
    market["volume_24h_fp"] = "-1.00"
    with pytest.raises(_error()):
        parse_market_data(market)


def test_a_negative_resting_count_raises():
    with pytest.raises(_error()):
        parse_orderbook(
            {"orderbook_fp": {"yes_dollars": [["0.4000", "-2.00"]], "no_dollars": []}}, TICKER
        )


@pytest.mark.parametrize("side", [None, "", "bid"])
def test_a_delta_without_a_yes_or_no_side_drops_the_book(side):
    # Without the check, a sideless delta fell through to the NO side.
    ws = _ws(on_orderbook=[])
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot.json")))
    bad = _spec("ws_orderbook_delta.json")
    if side is None:
        del bad["msg"]["side"]
    else:
        bad["msg"]["side"] = side
    ws._handle_message(json.dumps(bad))
    assert ws.get_orderbook("FED-23DEC-T3.00") is None


# ══ Round 1 (tau's adjudication, 2026-10-02) ══════════════════════════════════════════════


def test_the_venue_fixtures_are_the_captured_bytes():
    import hashlib

    want = {
        "market_single.json": "6dcfaf1459539e2f6bad3603474728f49df08e040ee352962cafcdb713250ad0",
        "markets_open_kxhighny.json": "352a7466c7397fc50e4c72128da114d836dcc2ed187f6032cf03c080f7659f53",
        "orderbook.json": "35e25515f1b40ecd3f0c9d20cf4575307e59959f657d1e62d18261a55100c0d8",
        "positions.json": "f41f53e3ea054c08cf55db57549181963aea0d13dd19e3f431f24c28eb01c8e4",
    }
    got = {name: hashlib.sha256((VENUE / name).read_bytes()).hexdigest() for name in want}
    assert got == want
    provenance = (REPO / "tests" / "fixtures" / "kalshi" / "PROVENANCE.md").read_text()
    assert all(h in provenance for h in want.values())


# ── K2: a NO price is complemented in Decimal, THEN rounded ──────────────────────────────


@pytest.mark.parametrize(
    ("no_price", "ask"), [("0.5650", 44), ("0.9950", 1), ("0.9850", 2), ("0.5550", 45)]
)
def test_a_rest_no_price_is_complemented_before_rounding(no_price, ask):
    book = parse_orderbook(
        {"orderbook_fp": {"yes_dollars": [], "no_dollars": [[no_price, "5.00"]]}}, TICKER
    )
    assert book.best_ask_cents == ask


def test_the_complement_agrees_with_the_market_records_yes_ask():
    # Same venue state, two endpoints: NO bid 0.9850 is YES ask 0.0150.
    book = parse_orderbook(
        {"orderbook_fp": {"yes_dollars": [], "no_dollars": [["0.9850", "5.00"]]}}, TICKER
    )
    md = parse_market_data(dict(_market(), yes_ask_dollars="0.0150"))
    assert book.best_ask_cents == md.yes_ask_cents == 2


@pytest.mark.parametrize(
    ("use_yes_price", "no_price", "ask"),
    [(False, "0.5650", 44), (True, "0.4350", 44), (False, "0.5550", 45), (True, "0.4450", 45)],
)
def test_a_ws_half_cent_no_level_rounds_half_up_under_both_conventions(
    use_yes_price, no_price, ask
):
    from sibyl.exchanges.kalshi.websocket import LocalOrderBook

    book = LocalOrderBook(contract_id="X", use_yes_price=use_yes_price)
    book.apply_delta({"side": "no", "price_dollars": no_price, "delta_fp": "3.00"}, seq=1)
    assert book.to_orderbook().best_ask_cents == ask


def test_a_yes_leg_book_round_trips_a_parsed_snapshot():
    # W14: apply_snapshot(OrderBook) honours the yes-leg convention.
    from sibyl.exchanges.kalshi.websocket import LocalOrderBook
    from sibyl.markets.base import OrderBook, OrderBookLevel

    for use_yes_price in (True, False):
        book = LocalOrderBook(contract_id="X", use_yes_price=use_yes_price)
        book.apply_snapshot(
            OrderBook(
                contract_id="X", yes_bids=[OrderBookLevel(40, 7)], yes_asks=[OrderBookLevel(44, 10)]
            ),
            seq=1,
        )
        out = book.to_orderbook()
        assert (out.best_bid_cents, out.best_ask_cents, out.yes_asks[0].quantity) == (40, 44, 10)


# ── K10: a REST empty side is [], null or absent; anything else raises ───────────────────


@pytest.mark.parametrize("empty", [[], None, "absent"])
def test_a_rest_empty_side_reads_as_empty(empty):
    # D17/D18 are superseded by K10: no empty-side REST book has been captured.
    fp: dict[str, Any] = {"no_dollars": [["0.5500", "3.00"]]}
    if empty != "absent":
        fp["yes_dollars"] = empty
    book = parse_orderbook({"orderbook_fp": fp}, TICKER)
    assert (book.yes_bids, book.best_ask_cents) == ([], 45)


@pytest.mark.parametrize("levels", [{"0.40": "3.00"}, "0.40", 7])
def test_a_rest_side_that_is_not_a_list_raises(levels):
    # B13
    with pytest.raises(_error()):
        parse_orderbook({"orderbook_fp": {"yes_dollars": levels, "no_dollars": []}}, TICKER)


@pytest.mark.parametrize("level", [["0.30"], ["0.30", "1.00", "x"], "0.30", ["1.5000", "1.00"]])
def test_a_malformed_book_level_raises(level):
    # B14 (REST): a short, long, scalar or out-of-range level.
    with pytest.raises(_error()):
        parse_orderbook({"orderbook_fp": {"yes_dollars": [level], "no_dollars": []}}, TICKER)


# ── K6: WS recovery ───────────────────────────────────────────────────────────────────────


class _Sock:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))


def _bad_delta() -> dict:
    bad = _spec("ws_orderbook_delta.json")
    del bad["msg"]["delta_fp"]
    return bad


def test_a_dropped_book_requests_one_snapshot_on_the_orderbook_sid():
    async def run():
        ws = _ws(on_orderbook=[])
        ws._ws = sock = _Sock()
        ws._handle_message(
            json.dumps(
                {"type": "subscribed", "id": 1, "msg": {"channel": "orderbook_delta", "sid": 7}}
            )
        )
        ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
        ws._handle_message(json.dumps(_bad_delta()))
        ws._handle_message(json.dumps(_bad_delta()))  # deduplicated while the request is open
        await asyncio.sleep(0)
        first = list(sock.sent)
        ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))  # it lands
        ws._handle_message(json.dumps(_bad_delta()))
        await asyncio.sleep(0)
        return ws, first, sock.sent

    ws, first, sent = asyncio.run(run())
    want = {
        "cmd": "update_subscription",
        "params": {"sids": [7], "market_tickers": ["FED-23DEC-T3.00"], "action": "get_snapshot"},
    }
    assert [{k: m[k] for k in ("cmd", "params")} for m in first] == [want]
    assert len(sent) == 2 and sent[1]["params"] == want["params"]


def test_a_dropped_book_with_no_sid_yet_resubscribes():
    async def run():
        ws = _ws(on_orderbook=[])
        ws._ws = sock = _Sock()
        ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
        ws._handle_message(json.dumps(_bad_delta()))
        await asyncio.sleep(0)
        return sock.sent

    (cmd,) = asyncio.run(run())
    assert cmd["cmd"] == "subscribe" and cmd["params"]["market_tickers"] == ["FED-23DEC-T3.00"]
    assert cmd["params"]["use_yes_price"] is True


@pytest.mark.parametrize(
    "frame",
    [
        {
            "type": "orderbook_snapshot",
            "sid": 2,
            "seq": 3,
            "msg": {"market_ticker": "FED-23DEC-T3.00", "yes_dollars_fp": [["0.30"]]},
        },
        {"type": "orderbook_snapshot", "sid": 2, "seq": 3, "msg": [1, 2]},
        {
            "type": "orderbook_delta",
            "sid": 2,
            "seq": 3,
            "msg": {
                "market_ticker": "FED-23DEC-T3.00",
                "side": "yes",
                "price_dollars": "inf",
                "delta_fp": "1.00",
            },
        },
        {"type": "ticker", "sid": 2, "msg": "not-a-dict"},
        {"type": "fill", "sid": 2, "msg": {"market_ticker": "X"}},
    ],
)
def test_a_malformed_frame_never_ends_the_receive_loop(frame):
    # B14 (WS): every malformed frame is logged and returns; a book frame drops the book.
    ws = _ws(on_orderbook=[], on_fill=[], on_ticker=[])
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
    ws._handle_message(json.dumps(frame))  # must not raise
    if frame["type"].startswith("orderbook") and isinstance(frame["msg"], dict):
        assert ws.get_orderbook("FED-23DEC-T3.00") is None


def test_a_snapshot_without_a_ticker_is_logged_and_builds_no_book(caplog):
    # W18
    snap = _spec("ws_orderbook_snapshot_yes_leg.json")
    del snap["msg"]["market_ticker"]
    ws = _ws(on_orderbook=[])
    with caplog.at_level("ERROR", logger="sibyl.exchanges.kalshi.websocket"):
        ws._handle_message(json.dumps(snap))
    assert ws._orderbooks == {}
    assert [r.levelname for r in caplog.records if "unreadable" in r.getMessage()] == ["ERROR"]


# ── K5: the error contract ────────────────────────────────────────────────────────────────


def test_a_payload_error_is_a_market_error_and_a_value_error():
    from sibyl.markets.base import MarketError

    assert issubclass(_error(), MarketError) and issubclass(_error(), ValueError)


def test_one_malformed_cancel_response_does_not_stop_the_other_stale_cancels():
    from datetime import UTC, datetime, timedelta
    from unittest.mock import AsyncMock

    from sibyl.execution.trade_executor import TrackedOrder, TradeExecutor
    from sibyl.markets.base import MarketClient, Order, OrderStatus
    from sibyl.trading.signal import Signal

    client = AsyncMock(spec=MarketClient)
    cancelled: list[str] = []

    async def _cancel(order_id: str):
        cancelled.append(order_id)
        if order_id == "bad":
            # The venue's cancel body, missing its order identity.
            return parse_order(
                {
                    k: v
                    for k, v in _spec("rest_order_resting_yes.json")["order"].items()
                    if k != "order_id"
                }
            )
        return Order(
            order_id=order_id,
            contract_id=TICKER,
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.CANCELLED,
        )

    client.cancel_order.side_effect = _cancel
    executor = TradeExecutor(client)
    old = datetime.now(UTC) - timedelta(hours=1)
    for oid in ("bad", "good"):
        sig = Signal(
            contract_id=TICKER,
            side=Side.YES,
            quantity=10,
            price_cents=55,
            edge_cents=5,
            model_prob=0.6,
            confidence=0.8,
            strategy="t",
        )
        order = Order(
            order_id=oid,
            contract_id=TICKER,
            side=Side.YES,
            price_cents=55,
            quantity=10,
            status=OrderStatus.OPEN,
        )
        executor._tracked[oid] = TrackedOrder(
            signal=sig, order=order, submitted_at=old, max_age_seconds=1.0
        )
    asyncio.run(executor.sweep_stale_orders())
    assert cancelled == ["bad", "good"]


# ── K7: our own counts ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("field", ["initial_count_fp", "fill_count_fp"])
@pytest.mark.parametrize("value", ["2.50", "-1.00"])
def test_an_order_count_that_is_fractional_or_negative_raises(field, value):
    # H13/H14 (fractional) and K7 (negative).
    raw = dict(_spec("rest_order_resting_yes.json")["order"], **{field: value})
    with pytest.raises(_error()):
        parse_order(raw)


def test_a_negative_fill_count_raises():
    (raw,) = _spec("rest_fills.json")["fills"]
    raw["count_fp"] = "-2.00"
    with pytest.raises(_error()):
        parse_fill(raw)


def test_a_negative_position_is_no_contracts_not_an_error():
    row = _position_row(position_fp="-3.00", market_exposure_dollars="1.2000")
    pos = parse_position(row)
    assert (pos.side, pos.quantity, pos.avg_entry_cents) == (Side.NO, 3, 40)


@pytest.mark.parametrize("drop", ["order_id", "taker_fill_cost_dollars", "maker_fill_cost_dollars"])
def test_an_executed_order_missing_identity_or_cost_raises(drop):
    # D05/D06/D07: never '' or 0.
    raw = dict(_spec("rest_order_executed_no.json")["order"])
    raw.pop(drop)
    with pytest.raises(_error()):
        parse_order(raw)


@pytest.mark.parametrize("source", ["rest", "ws"])
@pytest.mark.parametrize(
    "drop", [("fill_id", "trade_id"), ("order_id",), ("ticker", "market_ticker")]
)
def test_a_fill_missing_an_identity_field_raises(source, drop):
    # D11/D12/D13, on the REST fill and the WS fill frame.
    raw = _spec("rest_fills.json")["fills"][0] if source == "rest" else _spec("ws_fill.json")["msg"]
    for k in drop:
        raw.pop(k, None)
    with pytest.raises(_error()):
        parse_fill(raw)


@pytest.mark.parametrize("drop", ["ticker", "market_exposure_dollars"])
def test_a_position_missing_identity_or_exposure_raises(drop):
    # D15/D16
    row = _position_row()
    row.pop(drop)
    with pytest.raises(_error()):
        parse_position(row)


def test_a_sub_cent_ws_fill_rounds_half_up_on_both_sides():
    # F03: yes 0.7550 -> 76; NO = 1 - 0.7550 = 0.2450 -> 25 (complement before rounding).
    msg = dict(_spec("ws_fill.json")["msg"], yes_price_dollars="0.7550")
    assert parse_fill(msg).price_cents == 76
    no = dict(msg, outcome_side="no", book_side="ask", side="no")
    assert parse_fill(no).price_cents == 25


def test_outcome_side_alone_decides_over_a_contrary_deprecated_side():
    # S06
    raw = dict(_spec("rest_order_resting_yes.json")["order"], outcome_side="no", side="yes")
    for k in ("book_side", "action"):
        raw.pop(k, None)
    raw["no_price_dollars"] = "0.4500"
    assert parse_order(raw).side == Side.NO


@pytest.mark.parametrize(
    ("path", "body"),
    [("/portfolio/fills", {"fills": {}}), ("/portfolio/positions", {"market_positions": None})],
)
def test_a_portfolio_list_that_is_not_a_list_raises(path, body):
    # D31
    method = "get_fills" if "fills" in path else "get_positions"

    async def run():
        client = _client({path: body})
        try:
            return await getattr(client, method)()
        finally:
            await client.close()

    with pytest.raises(_error()):
        asyncio.run(run())


def test_an_nhl_market_without_volume_fp_raises_instead_of_reading_0(monkeypatch):
    # O05
    from sibyl.monitoring.opportunities import nhl

    page = dict(_venue("markets_open_kxhighny.json"), cursor="")
    for m in page["markets"]:
        m.pop("volume_fp")
    real = httpx.AsyncClient

    def _client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = _Routes({"/markets": page})
        kwargs.setdefault("base_url", "https://api.elections.kalshi.com")
        return real(*args, **kwargs)

    monkeypatch.setattr(nhl.httpx, "AsyncClient", _client_factory)
    with pytest.raises(_error()):
        asyncio.run(nhl.NHLOpportunityScanner()._fetch_open_kalshi_markets())


# ── K4: the settle readers read `result` whatever else the venue omits ───────────────────


def _settled_without_price_or_counts() -> dict[str, Any]:
    body = _venue("market_single.json")
    body["market"].update(status="finalized", result="yes")
    for k in ("last_price_dollars", "volume_fp", "open_interest_fp", "volume_24h_fp"):
        body["market"].pop(k)
    return body


def test_the_factory_result_reader_reads_a_settled_market_without_price_or_counts(monkeypatch):
    from sibyl.cli import factory
    from sibyl.exchanges.kalshi import auth as kauth
    from sibyl.exchanges.kalshi import client as kclient

    built = _client({f"/markets/{TICKER}": _settled_without_price_or_counts()})
    monkeypatch.setattr(kauth.KalshiAuth, "from_env", classmethod(lambda cls: MagicMock()))
    monkeypatch.setattr(kclient, "KalshiClient", lambda **kw: built)
    results, gone = factory._kalshi_results_detailed([TICKER])
    assert (results, gone) == ({TICKER: "yes"}, set())


def test_the_crypto_settlement_poller_reads_a_settled_market_without_price_or_counts(tmp_path):
    from sibyl.domains.crypto.settlement_poller import CryptoSettlementPoller

    async def run():
        client = _client({f"/markets/{TICKER}": _settled_without_price_or_counts()})
        poller = CryptoSettlementPoller(
            client=client,
            decisions_path=tmp_path / "d.jsonl",
            outcomes_path=tmp_path / "o.jsonl",
            cache_path=tmp_path / "c.jsonl",
        )
        try:
            return await poller._fetch_result(TICKER)
        finally:
            await client.close()

    assert asyncio.run(run()) == "yes"


# ── K8: a listing count of None reaches its readers safely ───────────────────────────────


def test_the_weather_scanner_carries_a_none_count_without_failing():
    from sibyl.domains.weather.market_scanner import WeatherMarketScanner

    market = _market()
    for k in ("volume_fp", "open_interest_fp"):
        market.pop(k)
    result = WeatherMarketScanner(MagicMock())._parse_market(parse_market_listing(market))
    assert result is not None and (result.volume, result.open_interest) == (None, None)


# ── K9: the price feed's permanent skip is a WARNING with its reason ─────────────────────


def test_the_price_feed_warns_when_it_stops_pricing_a_contract(caplog):
    from sibyl.execution.price_feed import KalshiPriceFeed

    market = _market()
    market.pop("last_price_dollars")

    class _Kalshi:
        async def get_market_data(self, contract_id: str):
            return parse_market_data(market)

    feed = KalshiPriceFeed(MagicMock(), _Kalshi())

    async def run():
        for _ in range(3):
            await feed.update([TICKER])

    with caplog.at_level("WARNING", logger="sibyl.execution.price_feed"):
        asyncio.run(run())
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and TICKER in r.getMessage()]
    assert len(warnings) == 1 and "KalshiPayloadError" in warnings[0].getMessage()


def test_a_zero_count_level_is_not_a_touch():
    # A level with nothing resting is no price at all; only a POSITIVE fraction keeps its
    # price at quantity 0.
    book = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.4100", "0.00"], ["0.4000", "2.00"]],
                "no_dollars": [["0.5600", "0.00"], ["0.5500", "1.00"]],
            }
        },
        TICKER,
    )
    assert (book.best_bid_cents, book.best_ask_cents) == (40, 45)


@pytest.mark.parametrize("domain", ["mlb", "nfl", "nhl"])
def test_a_sports_market_without_open_interest_fp_raises_like_volume(domain, monkeypatch):
    # K8: open interest follows the volume rule (no `or 0`, no fallback to the removed key).
    from sibyl.monitoring.opportunities import nhl
    from sibyl.monitoring.opportunities.mlb import MLBOpportunityScanner
    from sibyl.monitoring.opportunities.nfl import NFLOpportunityScanner

    market = _market()
    market.pop("open_interest_fp")
    market["open_interest"] = 5  # the removed integer key must not stand in
    if domain == "mlb":
        scanner = MLBOpportunityScanner()
        scanner._parser = _Parser("world_series")  # type: ignore[assignment]
        with pytest.raises(_error()):
            scanner._score_one(market, {}, {})
    elif domain == "nfl":
        nfl_scanner = NFLOpportunityScanner()
        nfl_scanner._parser = _Parser("win")  # type: ignore[assignment]
        nfl_scanner._model = None
        with pytest.raises(_error()):
            nfl_scanner._score_one(market, {})
    else:
        page = {"markets": [market], "cursor": ""}
        real = httpx.AsyncClient

        def _client_factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = _Routes({"/markets": page})
            kwargs.setdefault("base_url", "https://api.elections.kalshi.com")
            return real(*args, **kwargs)

        monkeypatch.setattr(nhl.httpx, "AsyncClient", _client_factory)
        with pytest.raises(_error()):
            asyncio.run(nhl.NHLOpportunityScanner()._fetch_open_kalshi_markets())


def test_repeated_bad_snapshots_request_one_snapshot_until_one_lands():
    # K6 dedup: a bad delta after a drop is ignored as an unknown ticker, so the dedup is for
    # bad SNAPSHOTS, which arrive whether or not a book exists.
    bad_snap = {
        "type": "orderbook_snapshot",
        "sid": 7,
        "seq": 3,
        "msg": {"market_ticker": "FED-23DEC-T3.00", "yes": [[8, 300]]},
    }

    async def run():
        ws = _ws(on_orderbook=[])
        ws._ws = sock = _Sock()
        ws._handle_message(
            json.dumps(
                {"type": "subscribed", "id": 1, "msg": {"channel": "orderbook_delta", "sid": 7}}
            )
        )
        for _ in range(3):
            ws._handle_message(json.dumps(bad_snap))
        await asyncio.sleep(0)
        return sock.sent

    sent = asyncio.run(run())
    assert [m["params"]["action"] for m in sent] == ["get_snapshot"]


# ══ Round 2 (tau's adjudication, 2026-10-03) ══════════════════════════════════════════════


# ── P1: a write the venue accepted but whose body cannot be read is never retried ────────


def _unreadable_order_body(order_id: str = "venue-1") -> dict:
    # The venue's 201 for an accepted order, with a fractional fill count sibyl cannot read.
    body = _spec("rest_order_resting_yes.json")
    body["order"].update(order_id=order_id, fill_count_fp="0.50")
    return body


def test_an_unreadable_place_response_is_order_state_unknown_with_the_venues_id():
    from sibyl.markets.base import Order, OrderStateUnknownError

    async def run():
        client = _client({"/portfolio/orders": _unreadable_order_body()})
        try:
            await client.place_order(
                Order(
                    order_id="mine-1",
                    contract_id=TICKER,
                    side=Side.YES,
                    price_cents=55,
                    quantity=10,
                )
            )
        finally:
            await client.close()

    with pytest.raises(OrderStateUnknownError) as info:
        asyncio.run(run())
    assert info.value.exchange_order_id == "venue-1"
    assert not isinstance(info.value, _error())  # not a payload error: never "just retry"


def test_the_executor_posts_an_accepted_order_exactly_once():
    # P1: the bug re-POSTed an accepted order (409, then REJECTED while the venue held it).
    from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor
    from sibyl.markets.base import OrderStatus
    from sibyl.trading.signal import Signal

    async def run():
        client = _client({"/portfolio/orders": _unreadable_order_body()})
        transport = client._http._transport
        executor = TradeExecutor(client, ExecutorConfig(max_retries=3))
        sig = Signal(
            contract_id=TICKER,
            side=Side.YES,
            quantity=10,
            price_cents=55,
            edge_cents=5,
            model_prob=0.6,
            confidence=0.8,
            strategy="t",
        )
        try:
            order = await executor.submit_signal(sig)
        finally:
            await client.close()
        return order, transport.seen, executor

    order, seen, executor = asyncio.run(run())
    assert seen.count("/portfolio/orders") == 1
    assert order is not None and order.status == OrderStatus.PENDING
    assert order.exchange_order_id == "venue-1"
    tracked = executor._tracked.get(order.order_id)
    assert tracked is not None and "phantom" in tracked.last_error


def test_an_unreadable_batch_item_stays_pending_with_its_venue_id():
    from sibyl.markets.base import Order, OrderStatus

    good = _spec("rest_order_resting_yes.json")["order"]
    bad = dict(good, order_id="venue-bad", fill_count_fp="0.50")

    async def run():
        client = _client(
            {"/portfolio/orders/batched": {"orders": [{"order": good}, {"order": bad}]}}
        )
        orders = [
            Order(
                order_id=f"mine-{i}", contract_id=TICKER, side=Side.YES, price_cents=55, quantity=10
            )
            for i in range(2)
        ]
        try:
            return await client.batch_place_orders(orders)
        finally:
            await client.close()

    first, second = asyncio.run(run())
    assert first.exchange_order_id == good["order_id"]
    assert (second.status, second.exchange_order_id) == (OrderStatus.PENDING, "venue-bad")


def test_an_unreadable_cancel_response_is_state_unknown_and_the_executor_does_not_raise():
    from sibyl.execution.trade_executor import TrackedOrder, TradeExecutor
    from sibyl.markets.base import Order, OrderStateUnknownError, OrderStatus
    from sibyl.trading.signal import Signal

    async def run():
        client = _client({"/portfolio/orders/ord-1": _unreadable_order_body("ord-1")})
        try:
            with pytest.raises(OrderStateUnknownError):
                await client.cancel_order("ord-1")
            executor = TradeExecutor(client)
            sig = Signal(
                contract_id=TICKER,
                side=Side.YES,
                quantity=10,
                price_cents=55,
                edge_cents=5,
                model_prob=0.6,
                confidence=0.8,
                strategy="t",
            )
            executor._tracked["ord-1"] = TrackedOrder(
                signal=sig,
                order=Order(
                    order_id="ord-1",
                    contract_id=TICKER,
                    side=Side.YES,
                    price_cents=55,
                    quantity=10,
                    status=OrderStatus.OPEN,
                ),
            )
            return await executor.cancel_order("ord-1")
        finally:
            await client.close()

    assert asyncio.run(run()) is None


# ── P3: book levels round conservatively; whole cents unchanged ──────────────────────────


def test_whole_cent_book_levels_are_unchanged_by_the_conservative_rounding():
    for c in range(1, 100):
        book = parse_orderbook(
            {
                "orderbook_fp": {
                    "yes_dollars": [[f"{c / 100:.4f}", "1.00"]],
                    "no_dollars": [[f"{c / 100:.4f}", "1.00"]],
                }
            },
            TICKER,
        )
        assert (book.best_bid_cents, book.best_ask_cents) == (c, 100 - c), c


@pytest.mark.parametrize(
    ("yes", "no", "bid", "ask"),
    [
        ("0.4350", "0.5650", 43, 44),  # bid floors, the complement 0.4350 ceils
        ("0.4450", "0.5550", 44, 45),  # half-up would lock the book at 45/45
        ("0.9990", "0.9990", 99, 1),  # never a 100c bid, never a 0c ask
        ("0.0120", "0.9850", 1, 2),
    ],
)
def test_a_sub_cent_book_rounds_bid_down_and_ask_up(yes, no, bid, ask):
    book = parse_orderbook(
        {"orderbook_fp": {"yes_dollars": [[yes, "1.00"]], "no_dollars": [[no, "1.00"]]}}, TICKER
    )
    assert (book.best_bid_cents, book.best_ask_cents) == (bid, ask)
    assert book.best_bid_cents < book.best_ask_cents or yes == "0.9990"


def test_a_ws_book_rounds_conservatively_under_both_conventions():
    from sibyl.exchanges.kalshi.websocket import LocalOrderBook

    for use_yes_price, no_price in ((False, "0.5650"), (True, "0.4350")):
        book = LocalOrderBook(contract_id="X", use_yes_price=use_yes_price)
        book.apply_delta({"side": "yes", "price_dollars": "0.4350", "delta_fp": "1.00"}, seq=1)
        book.apply_delta({"side": "no", "price_dollars": no_price, "delta_fp": "1.00"}, seq=2)
        out = book.to_orderbook()
        assert (out.best_bid_cents, out.best_ask_cents) == (43, 44)


def test_fills_keep_half_up_while_books_round_conservatively():
    msg = dict(_spec("ws_fill.json")["msg"], yes_price_dollars="0.4350")
    assert parse_fill(msg).price_cents == 44
    book = parse_orderbook(
        {"orderbook_fp": {"yes_dollars": [["0.4350", "1.00"]], "no_dollars": []}}, TICKER
    )
    assert book.best_bid_cents == 43


def test_no_levels_landing_on_one_cent_are_summed_and_repeated_prices_too():
    book = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "1.00"], ["0.4000", "2.00"]],
                "no_dollars": [["0.5640", "1.50"], ["0.5620", "1.50"]],
            }
        },
        TICKER,
    )
    # 1 - 0.5640 = 0.4360 and 1 - 0.5620 = 0.4380 both ceil to 44.
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_asks] == [(44, 3)]
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_bids] == [(40, 3)]


# ── P4: hardening ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", ["0.0000", "1.0000"])
def test_a_price_at_either_bound_is_accepted(raw):
    from sibyl.exchanges.kalshi.schemas import dollars_to_cents, price_dollars

    assert price_dollars(raw, field="x") in (0, 1)
    assert dollars_to_cents(raw, field="x") in (0, 100)


@pytest.mark.parametrize("raw", ["1.0001", "-0.0001", "1e30"])
def test_a_price_outside_zero_to_one_raises(raw):
    from sibyl.exchanges.kalshi.schemas import dollars_to_cents

    with pytest.raises(_error()):
        dollars_to_cents(raw, field="yes_bid_dollars")


def test_an_absurd_fee_raises_a_payload_error_not_invalid_operation():
    (raw,) = _spec("rest_fills.json")["fills"]
    raw["fee_cost"] = "1e30"
    with pytest.raises(_error()):
        parse_fill(raw)


def test_a_fee_above_one_dollar_is_a_fee_not_an_out_of_range_price():
    (raw,) = _spec("rest_fills.json")["fills"]
    raw["fee_cost"] = "1.750000"
    assert parse_fill(raw).fee_cents == 175


def test_an_absurd_ts_ms_raises_a_payload_error():
    msg = dict(_spec("ws_fill.json")["msg"], ts_ms=10**20)
    msg.pop("created_time", None)
    with pytest.raises(_error()):
        parse_fill(msg)


def test_a_contract_with_an_unreadable_last_price_reads_none():
    contract = parse_contract(dict(_market(), last_price_dollars="abc"))
    assert contract.last_price_cents is None


def test_an_order_missing_its_ticker_raises():
    # P5
    raw = dict(_spec("rest_order_resting_yes.json")["order"])
    raw.pop("ticker")
    with pytest.raises(_error()):
        parse_order(raw)


@pytest.mark.parametrize("side", ["yes_dollars", "no_dollars"])
@pytest.mark.parametrize("empty", [None, "absent"])
def test_a_rest_empty_side_reads_as_empty_on_either_side(side, empty):
    fp: dict[str, Any] = {"yes_dollars": [["0.4000", "3.00"]], "no_dollars": [["0.5500", "3.00"]]}
    if empty == "absent":
        del fp[side]
    else:
        fp[side] = empty
    book = parse_orderbook({"orderbook_fp": fp}, TICKER)
    assert (book.yes_bids == []) == (side == "yes_dollars")
    assert (book.yes_asks == []) == (side == "no_dollars")


@pytest.mark.parametrize("falsy", [{}, "", 0, False])
def test_a_falsy_non_list_side_raises(falsy):
    with pytest.raises(_error()):
        parse_orderbook({"orderbook_fp": {"yes_dollars": falsy, "no_dollars": []}}, TICKER)


@pytest.mark.parametrize("raw", ["[1, 2]", '"a string"', "7", "null"])
def test_a_frame_that_is_not_an_object_is_ignored(raw):
    _ws(on_orderbook=[])._handle_message(raw)  # must not raise


def test_a_frame_with_an_unhashable_ticker_never_raises():
    ws = _ws(on_orderbook=[])
    ws._handle_message(
        json.dumps(
            {"type": "orderbook_snapshot", "sid": 2, "seq": 1, "msg": {"market_ticker": [1]}}
        )
    )
    ws._handle_message(
        json.dumps(
            {"type": "orderbook_delta", "sid": 2, "seq": 2, "msg": {"market_ticker": {"a": 1}}}
        )
    )
    assert ws._orderbooks == {}


@pytest.mark.parametrize(
    "exc", [TypeError, ValueError, OverflowError, OSError, KeyError, IndexError, AttributeError]
)
def test_every_frame_error_is_caught_and_drops_the_book(monkeypatch, exc):
    from sibyl.exchanges.kalshi import websocket as kws

    ws = _ws(on_orderbook=[])
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
    assert ws.get_orderbook("FED-23DEC-T3.00") is not None

    def _boom(msg):
        raise exc("injected")

    monkeypatch.setattr(kws, "snapshot_levels", _boom)
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))  # must not raise
    assert ws.get_orderbook("FED-23DEC-T3.00") is None


def test_a_consumer_callback_error_keeps_the_book_and_requests_nothing(caplog):
    def _consumer(_book):
        raise RuntimeError("consumer bug")

    async def run():
        ws = _ws()
        ws.on_orderbook = _consumer
        ws._ws = sock = _Sock()
        with caplog.at_level("ERROR", logger="sibyl.exchanges.kalshi.websocket"):
            ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot_yes_leg.json")))
        await asyncio.sleep(0)
        return ws, sock.sent

    ws, sent = asyncio.run(run())
    assert ws.get_orderbook("FED-23DEC-T3.00") is not None
    assert sent == [] and ws._snapshot_requests == set()
    assert any("consumer callback failed" in r.getMessage() for r in caplog.records)


def test_a_local_book_has_no_default_convention():
    from sibyl.exchanges.kalshi.websocket import LocalOrderBook

    with pytest.raises(TypeError):
        LocalOrderBook(contract_id="X")  # type: ignore[call-arg]


def test_a_negative_fee_raises():
    (raw,) = _spec("rest_fills.json")["fills"]
    raw["fee_cost"] = "-0.010000"
    with pytest.raises(_error()):
        parse_fill(raw)


# ══ Round 3 (tau's adjudication, 2026-10-03) ══════════════════════════════════════════════


_DUPLICATE = (409, {"error": {"code": "order_already_exists", "message": "duplicate order"}})


class _Scripted(httpx.AsyncBaseTransport):
    """Request N gets reply N: an httpx exception class (raised) or ``(status, body)``
    (``bytes`` sent raw, so a JSON null is ``b"null"``; anything else as JSON). Once the script runs out every request gets
    the 409 a venue answers to a re-sent client_order_id after the first write landed."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.seen: list[tuple[str, str]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, request.url.path.split("/trade-api/v2", 1)[-1]))
        reply = self.replies.pop(0) if self.replies else _DUPLICATE
        if isinstance(reply, type):
            raise reply("scripted", request=request)
        status, body = reply
        if isinstance(body, bytes):
            return httpx.Response(status, content=body, request=request)
        return httpx.Response(status, json=body, request=request)


def _scripted_client(*replies: Any):
    from sibyl.exchanges.kalshi.client import KalshiClient, KalshiClientConfig

    client = KalshiClient(
        auth=MagicMock(),
        demo=True,
        config=KalshiClientConfig(max_retries=3, initial_backoff_ms=1),
    )
    client._http = httpx.AsyncClient(
        base_url="https://demo-api.kalshi.co/trade-api/v2", transport=_Scripted(*replies)
    )
    return client


def _signal(contract_id: str = TICKER):
    from sibyl.trading.signal import Signal

    return Signal(
        contract_id=contract_id,
        side=Side.YES,
        quantity=10,
        price_cents=55,
        edge_cents=5,
        model_prob=0.6,
        confidence=0.8,
        strategy="t",
    )


def _through_the_executor(*replies: Any, signals: int = 1):
    """Submit through TradeExecutor (one order, or a batch of ``signals``) against the
    script; returns (orders, requests seen, executor)."""
    from sibyl.execution.trade_executor import ExecutorConfig, TradeExecutor

    async def run():
        client = _scripted_client(*replies)
        transport = client._http._transport
        executor = TradeExecutor(client, ExecutorConfig(max_retries=3, initial_backoff_ms=1))
        try:
            if signals == 1:
                orders = [await executor.submit_signal(_signal())]
            else:
                orders = await executor.submit_signals(
                    [_signal(f"{TICKER}-{i}") for i in range(signals)]
                )
        finally:
            await client.close()
        return orders, transport.seen, executor

    return asyncio.run(run())


def _flagged_pending(orders: list, executor: Any, venue_id: str = "") -> None:
    for order in orders:
        assert order is not None and order.status == OrderStatus.PENDING
        assert order.exchange_order_id == venue_id
        tracked = executor._tracked.get(order.order_id)
        assert tracked is not None and "phantom" in tracked.last_error


# ── F3: a write is sent at most once; a timeout, 5xx or 409 on it is state-unknown ────────


@pytest.mark.parametrize(
    "first",
    [
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ConnectTimeout,
        httpx.RemoteProtocolError,
        (503, {"error": "unavailable"}),
        (500, b""),
        _DUPLICATE,
        httpx.DecodingError,
    ],
    ids=[
        "read-timeout",
        "write-timeout",
        "connect-timeout",
        "protocol",
        "503",
        "500",
        "409",
        "decoding",
    ],
)
def test_a_write_the_venue_may_have_taken_is_posted_once_and_kept_pending(first):
    # The bug: _request re-POSTed it, the venue's 409 duplicate became a generic MarketError,
    # the executor retried that, and the order was recorded REJECTED while it was live.
    orders, seen, executor = _through_the_executor(first)
    assert seen == [("POST", "/portfolio/orders")]
    _flagged_pending(orders, executor)


def test_a_cancel_that_times_out_is_sent_once_and_is_state_unknown():
    from sibyl.markets.base import OrderStateUnknownError

    async def run():
        client = _scripted_client(httpx.ReadTimeout)
        try:
            with pytest.raises(OrderStateUnknownError):
                await client.cancel_order("ord-1")
        finally:
            await client.close()
        return client._http._transport.seen

    assert asyncio.run(run()) == [("DELETE", "/portfolio/orders/ord-1")]


def test_a_write_connect_error_is_sent_once_and_left_to_the_caller():
    # A connect error is raised before anything is sent: a connection error the caller may
    # retry, never state-unknown, and _request itself does not re-send.
    from sibyl.markets.base import MarketConnectionError, Order, OrderStateUnknownError

    async def run():
        client = _scripted_client(httpx.ConnectError)
        try:
            with pytest.raises(MarketConnectionError) as info:
                await client.place_order(
                    Order(
                        order_id="m", contract_id=TICKER, side=Side.YES, price_cents=55, quantity=1
                    )
                )
        finally:
            await client.close()
        return info.value, client._http._transport.seen

    error, seen = asyncio.run(run())
    assert seen == [("POST", "/portfolio/orders")]
    assert not isinstance(error, OrderStateUnknownError)


def test_the_executor_may_resend_after_a_connect_error():
    # Control: nothing reached the venue, so the executor's own retry places the order.
    orders, seen, _ = _through_the_executor(
        httpx.ConnectError, (201, _spec("rest_order_resting_yes.json"))
    )
    assert seen == [("POST", "/portfolio/orders")] * 2
    (order,) = orders
    assert order.status == OrderStatus.OPEN and order.exchange_order_id


def test_a_rate_limited_write_is_still_retried():
    # A 429 is the venue refusing before it acts, so a re-send cannot duplicate.
    from sibyl.markets.base import Order

    async def run():
        client = _scripted_client((429, {}), (201, _spec("rest_order_resting_yes.json")))
        try:
            order = await client.place_order(
                Order(order_id="m", contract_id=TICKER, side=Side.YES, price_cents=55, quantity=1)
            )
        finally:
            await client.close()
        return order, client._http._transport.seen

    order, seen = asyncio.run(run())
    assert seen == [("POST", "/portfolio/orders")] * 2
    assert order.status == OrderStatus.OPEN


def _read(*replies: Any):
    async def run():
        client = _scripted_client(*replies)
        try:
            return await client._request("GET", "/markets/X"), client._http._transport.seen
        finally:
            await client.close()

    return asyncio.run(run())


def test_a_read_still_retries_a_timeout_a_connect_error_and_a_5xx():
    body, seen = _read(httpx.ReadTimeout, httpx.ConnectError, (503, {}), (200, {"ok": 1}))
    assert body == {"ok": 1} and len(seen) == 4


@pytest.mark.parametrize(
    ("reply", "raised"),
    [
        (_DUPLICATE, "MarketError"),
        ((200, b"<html>"), "ValueError"),
        (httpx.RemoteProtocolError, "RemoteProtocolError"),
        (httpx.DecodingError, "DecodingError"),
    ],
    ids=["409", "not-json", "protocol", "decoding"],
)
def test_a_read_failure_is_never_state_unknown(reply, raised):
    from sibyl.markets.base import OrderStateUnknownError

    with pytest.raises(Exception) as info:
        _read(reply)
    assert not isinstance(info.value, OrderStateUnknownError)
    assert raised in {c.__name__ for c in type(info.value).__mro__}


# ── F2: the WHOLE 2xx write body: a non-object envelope or non-JSON is state-unknown ──────


@pytest.mark.parametrize(
    ("reply", "venue_id"),
    [
        ((201, b"null"), ""),
        ((201, []), ""),
        ((201, {"order": None}), ""),
        ((201, {"order": ["x"]}), ""),
        ((201, b""), ""),
        ((201, b'{"order": {"order_id": "venue-7", "ticker": "KXHIGH'), "venue-7"),
        ((201, b"<html>bad gateway</html>"), ""),
        ((204, b""), ""),
    ],
    ids=["null", "array", "order-null", "order-array", "empty", "truncated", "html", "204"],
)
def test_an_unreadable_2xx_place_is_posted_once_and_kept_pending(reply, venue_id):
    orders, seen, executor = _through_the_executor(reply)
    assert seen == [("POST", "/portfolio/orders")]
    _flagged_pending(orders, executor, venue_id)


def test_any_2xx_on_a_write_is_an_acceptance():
    # A 202 was an "unexpected status": a retryable MarketError, so the order was re-POSTed.
    orders, seen, _ = _through_the_executor((202, _spec("rest_order_resting_yes.json")))
    assert seen == [("POST", "/portfolio/orders")]
    (order,) = orders
    assert order.status == OrderStatus.OPEN
    assert order.exchange_order_id == "ee587a1c-8b87-4dcf-b721-9f6f790619fa"


@pytest.mark.parametrize("envelope", [b"null", [], b"not json"], ids=["null", "array", "not-json"])
def test_an_unreadable_2xx_cancel_is_state_unknown(envelope):
    from sibyl.markets.base import OrderStateUnknownError

    async def run():
        client = _scripted_client((200, envelope))
        try:
            with pytest.raises(OrderStateUnknownError):
                await client.cancel_order("ord-1")
        finally:
            await client.close()
        return client._http._transport.seen

    assert asyncio.run(run()) == [("DELETE", "/portfolio/orders/ord-1")]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ('{"order": {"order_id": "v-1", "client_order_id": "mine-1", "tick', "v-1"),
        ('{"order": {"order_id" : "v-1", "tick', "v-1"),  # whitespace around the colon
        ('{"order": {"order_id": "v-1", "x": {"order_id": "v-1"', "v-1"),  # one id, twice
        ('{"order": {"client_order_id": "mine-1", "tick', None),  # ours, not the venue's
        ('{"orders": [{"order": {"order_id": "a"}}, {"order": {"order_id": "b"', None),
        ('{"order": {"order_id": "", "tick', None),
        ("", None),
    ],
)
def test_the_venue_id_salvaged_from_a_body_that_is_not_json(text, found):
    from sibyl.exchanges.kalshi.client import _order_id_in_text

    assert _order_id_in_text(text) == found


# ── F2 for the batch: the envelope, the pairing, and each item ───────────────────────────


@pytest.mark.parametrize(
    "reply",
    [
        (201, b"null"),
        (201, {"orders": None}),
        (201, {"orders": [{"order": _spec("rest_order_resting_yes.json")["order"]}]}),
        (503, {}),
        httpx.ReadTimeout,
    ],
    ids=["null", "orders-null", "one-item-for-two", "503", "timeout"],
)
def test_a_batch_the_venue_may_have_taken_is_posted_once_and_kept_pending(reply):
    orders, seen, executor = _through_the_executor(reply, signals=2)
    assert seen == [("POST", "/portfolio/orders/batched")]
    assert len(orders) == 2
    _flagged_pending(orders, executor)


def test_an_unreadable_batch_item_beside_a_readable_one():
    from sibyl.markets.base import Order

    good = _spec("rest_order_resting_yes.json")["order"]

    async def run():
        client = _scripted_client((201, {"orders": [{"order": good}, None]}))
        orders = [
            Order(order_id=f"m-{i}", contract_id=TICKER, side=Side.YES, price_cents=55, quantity=1)
            for i in range(2)
        ]
        try:
            return await client.batch_place_orders(orders)
        finally:
            await client.close()

    first, second = asyncio.run(run())
    assert (first.status, first.exchange_order_id) == (OrderStatus.OPEN, good["order_id"])
    assert (second.status, second.exchange_order_id) == (OrderStatus.PENDING, "")


# ── F4: a fill's YES price and an order's average fill are prices in [0, 1] ──────────────


@pytest.mark.parametrize("yes", ["1.0100", "-0.0100", "1e999999"])
@pytest.mark.parametrize("side", ["yes", "no"])
def test_a_ws_fill_yes_price_outside_a_dollar_raises(yes, side):
    msg = dict(_spec("ws_fill.json")["msg"], yes_price_dollars=yes)
    msg.update(outcome_side=side, side=side, book_side="bid" if side == "yes" else "ask")
    with pytest.raises(_error()):
        parse_fill(msg)


@pytest.mark.parametrize(("yes", "yes_cents", "no_cents"), [("0.0000", 0, 100), ("1.0000", 100, 0)])
def test_a_ws_fill_yes_price_at_the_ends_of_a_dollar_reads(yes, yes_cents, no_cents):
    msg = dict(_spec("ws_fill.json")["msg"], yes_price_dollars=yes)
    assert parse_fill(msg).price_cents == yes_cents
    no = dict(msg, outcome_side="no", side="no", book_side="ask")
    assert parse_fill(no).price_cents == no_cents


def _executed_order(taker: str, maker: str = "0.0000") -> dict:
    raw = _spec("rest_order_resting_yes.json")["order"]
    raw.update(
        status="executed",
        fill_count_fp="10.00",
        remaining_count_fp="0.00",
        taker_fill_cost_dollars=taker,
        maker_fill_cost_dollars=maker,
    )
    return raw


@pytest.mark.parametrize(
    ("taker", "maker", "avg"),
    [("0.0000", "0.0000", 0), ("10.0000", "0.0000", 100), ("5.0000", "0.5100", 55)],
)
def test_an_average_fill_inside_a_dollar_reads(taker, maker, avg):
    assert parse_order(_executed_order(taker, maker)).avg_fill_price_cents == avg


@pytest.mark.parametrize(
    ("taker", "maker"),
    [("10.0100", "0.0000"), ("-0.1000", "0.0000"), ("5.0000", "-5.0100"), ("1e15", "1e15")],
)
def test_an_average_fill_outside_a_dollar_raises(taker, maker):
    with pytest.raises(_error()):
        parse_order(_executed_order(taker, maker))


def test_a_fee_too_large_for_decimal_arithmetic_is_a_payload_error():
    # Was a bare decimal.Overflow: neither a MarketError nor a ValueError.
    (raw,) = _spec("rest_fills.json")["fills"]
    raw["fee_cost"] = "1e999999"
    with pytest.raises(_error()):
        parse_fill(raw)


def test_a_fixed_point_value_is_bounded_below_1e16():
    # "1e999999" as a count ran int() for over 20 s; the bound refuses it before any math.
    from sibyl.exchanges.kalshi.schemas import market_count, whole_count

    assert market_count("9999999999999999", field="x") == 9_999_999_999_999_999
    assert whole_count("-9999999999999999", field="x", signed=True) == -9_999_999_999_999_999
    for raw in ("1e16", "10000000000000000", "1e999999"):
        with pytest.raises(_error()):
            market_count(raw, field="x")
    with pytest.raises(_error()):
        whole_count("-1e16", field="x", signed=True)


@pytest.mark.parametrize(("body", "ok"), [({"exchange_active": True}, True), ([], False)])
def test_the_exchange_status_must_be_an_object(body, ok):
    async def run():
        client = _scripted_client((200, body))
        try:
            return await client.get_exchange_status()
        finally:
            await client.close()

    if ok:
        assert asyncio.run(run()) == body
    else:
        with pytest.raises(_error()):
            asyncio.run(run())


@pytest.mark.parametrize("dollars", ["1e30", "9e999999"], ids=["invalid-operation", "overflow"])
def test_cents_conversion_wraps_every_decimal_signal(dollars):
    # Behind the 1e16 bound no venue value reaches these; the wrap is the second line.
    from decimal import Decimal

    from sibyl.exchanges.kalshi.schemas import ROUND_HALF_UP, _quantize_cents

    with pytest.raises(_error()):
        _quantize_cents(Decimal(dollars), field="x", rounding=ROUND_HALF_UP)


# ══ Round 4 (tau's adjudication, 2026-10-06) ══════════════════════════════════════════════


# ── R4-1: an order the model refuses, on a 2xx write, is state-unknown too ───────────────


@pytest.mark.parametrize(
    "over",
    [
        {"initial_count_fp": "0.00"},
        {"yes_price_dollars": "1.0000"},
        {"yes_price_dollars": "0.0040"},
    ],
    ids=["count-0", "price-100c", "sub-cent-to-0c"],
)
def test_an_order_the_model_refuses_on_a_2xx_place_is_posted_once_and_kept_pending(over):
    # The Order model raised a plain ValueError, which escaped the executor unflagged.
    body = _spec("rest_order_resting_yes.json")
    body["order"].update(order_id="venue-9", **over)
    orders, seen, executor = _through_the_executor((201, body))
    assert seen == [("POST", "/portfolio/orders")]
    _flagged_pending(orders, executor, "venue-9")


def test_a_batch_item_the_model_refuses_stays_pending_beside_a_readable_one():
    # It aborted the whole batch.
    good = _spec("rest_order_resting_yes.json")["order"]
    bad = dict(good, order_id="venue-bad", initial_count_fp="0.00")
    orders, seen, _ = _through_the_executor(
        (201, {"orders": [{"order": good}, {"order": bad}]}), signals=2
    )
    assert seen == [("POST", "/portfolio/orders/batched")]
    first, second = orders
    assert (first.status, first.exchange_order_id) == (OrderStatus.OPEN, good["order_id"])
    assert (second.status, second.exchange_order_id) == (OrderStatus.PENDING, "venue-bad")


# ── R4-2: the batch cancel is a write: sent once, a timeout is state-unknown ─────────────


def test_a_batch_cancel_that_times_out_is_sent_once_and_is_state_unknown():
    from sibyl.markets.base import OrderStateUnknownError

    listing = (200, {"orders": [{"order_id": "a"}, {"order_id": "b"}], "cursor": ""})

    async def run():
        client = _scripted_client(listing, httpx.ReadTimeout)
        try:
            with pytest.raises(OrderStateUnknownError):
                await client.cancel_all_orders()
        finally:
            await client.close()
        return client._http._transport.seen

    assert asyncio.run(run()) == [
        ("GET", "/portfolio/orders"),
        ("DELETE", "/portfolio/orders/batched"),
    ]


# ══ Rules text: opt-in on the listing parser (NFL prop terms, migration 075) ═══════════════
#
# The KXHIGHNY page below is the SAME ENDPOINT (GET /markets) and the SAME PARSER
# (parse_market_listing) the NFL prop capture uses. It is NOT an NFL sample: no NFL prop
# bytes have been captured yet, and the first capture run's rows become that fixture.

# parse_market_listing's DEFAULT output for each market on markets_open_kxhighny.json,
# FROZEN from origin/main 269d18c24 (before with_rules existed). Pinned as data, not by
# calling the parser twice: kalshi_reindex.py (a live gmk timer) hashes the listing dict's
# "rules_primary" into its content hash, so a default that grew a key would move every
# hash it has stored. Any new key, dropped key or changed value fails here.
_FROZEN_DEFAULT_LISTING: dict[str, dict[str, Any]] = {
    "KXHIGHNY-26OCT03-T75": {
        "ticker": "KXHIGHNY-26OCT03-T75",
        "event_ticker": "KXHIGHNY-26OCT03",
        "title": "Will the maximum temperature be >75° on Oct 3, 2026?",
        "status": "active",
        "market_type": "binary",
        "yes_bid": 1,
        "yes_ask": 2,
        "yes_bid_size": 371,
        "yes_ask_size": 28,
        "last_price": 1,
        "volume": 1918,
        "open_interest": 1359,
        "expiry": "2026-10-04T19:00:00Z",
        "domain": "",
        "strike_type": "greater",
        "floor_strike": 75.0,
        "cap_strike": None,
        "result": None,
        "open_time": "2026-10-02T14:00:00Z",
        "close_time": "2026-10-04T05:00:00Z",
        "expiration_value": "",
        "settlement_ts": None,
        "settlement_value": None,
    },
    "KXHIGHNY-26OCT03-T68": {
        "ticker": "KXHIGHNY-26OCT03-T68",
        "event_ticker": "KXHIGHNY-26OCT03",
        "title": "Will the maximum temperature be <68° on Oct 3, 2026?",
        "status": "active",
        "market_type": "binary",
        "yes_bid": 1,
        "yes_ask": 2,
        "yes_bid_size": 1252,
        "yes_ask_size": 192,
        "last_price": 1,
        "volume": 271,
        "open_interest": 268,
        "expiry": "2026-10-04T19:00:00Z",
        "domain": "",
        "strike_type": "less",
        "floor_strike": None,
        "cap_strike": 68.0,
        "result": None,
        "open_time": "2026-10-02T14:00:00Z",
        "close_time": "2026-10-04T05:00:00Z",
        "expiration_value": "",
        "settlement_ts": None,
        "settlement_value": None,
    },
    "KXHIGHNY-26OCT03-B74.5": {
        "ticker": "KXHIGHNY-26OCT03-B74.5",
        "event_ticker": "KXHIGHNY-26OCT03",
        "title": "Will the maximum temperature be 74-75° on Oct 3, 2026?",
        "status": "active",
        "market_type": "binary",
        "yes_bid": 4,
        "yes_ask": 5,
        "yes_bid_size": 83,
        "yes_ask_size": 23,
        "last_price": 4,
        "volume": 732,
        "open_interest": 570,
        "expiry": "2026-10-04T19:00:00Z",
        "domain": "",
        "strike_type": "between",
        "floor_strike": 74.0,
        "cap_strike": 75.0,
        "result": None,
        "open_time": "2026-10-02T14:00:00Z",
        "close_time": "2026-10-04T05:00:00Z",
        "expiration_value": "",
        "settlement_ts": None,
        "settlement_value": None,
    },
}


def test_the_default_listing_is_byte_for_byte_the_frozen_pre_rules_output():
    """Same endpoint and parser as the NFL prop capture, NOT an NFL sample.

    The default path (no ``with_rules``) must equal the output frozen from origin/main,
    key set and values, for every market on the page, and carry no ``rules_*`` key.
    """
    markets = _venue("markets_open_kxhighny.json")["markets"]
    assert [m["ticker"] for m in markets] == list(_FROZEN_DEFAULT_LISTING)
    for raw in markets:
        # the venue DID send the text: the default drops it by choice, not by absence
        assert isinstance(raw["rules_primary"], str) and isinstance(raw["rules_secondary"], str)
        got = parse_market_listing(raw)
        assert not [k for k in got if k.startswith("rules")], got.keys()
        assert list(got) == list(_FROZEN_DEFAULT_LISTING[raw["ticker"]])  # key ORDER too
        assert got == _FROZEN_DEFAULT_LISTING[raw["ticker"]]
        assert json.dumps(got, ensure_ascii=False) == json.dumps(
            _FROZEN_DEFAULT_LISTING[raw["ticker"]], ensure_ascii=False
        )


def test_with_rules_adds_the_venue_text_verbatim_and_nothing_else():
    """Same endpoint and parser as the NFL prop capture, NOT an NFL sample.

    ``with_rules=True`` is the default output plus exactly ``rules_primary`` and
    ``rules_secondary``, each the raw JSON string value, compared on the file's own bytes.
    """
    raw_text = (VENUE / "markets_open_kxhighny.json").read_text(encoding="utf-8")
    for raw in json.loads(raw_text)["markets"]:
        got = parse_market_listing(raw, with_rules=True)
        assert {k: v for k, v in got.items() if not k.startswith("rules_")} == (
            _FROZEN_DEFAULT_LISTING[raw["ticker"]]
        )
        assert set(got) - set(_FROZEN_DEFAULT_LISTING[raw["ticker"]]) == {
            "rules_primary",
            "rules_secondary",
        }
        for key in ("rules_primary", "rules_secondary"):
            assert got[key] == raw[key]
            # the JSON-escaped form of the value occurs verbatim in the file's bytes
            assert json.dumps(got[key], ensure_ascii=False) in raw_text
    assert (
        "CLINYC"
        in parse_market_listing(json.loads(raw_text)["markets"][0], with_rules=True)[
            "rules_primary"
        ]
    )


@pytest.mark.parametrize(
    "value", [None, 0, 12.5, True, ["text"], {"text": "x"}], ids=lambda v: repr(v)
)
def test_with_rules_a_non_string_value_is_none(value):
    raw = _venue("markets_open_kxhighny.json")["markets"][0]
    raw["rules_primary"] = value
    raw["rules_secondary"] = value
    got = parse_market_listing(raw, with_rules=True)
    assert got["rules_primary"] is None and got["rules_secondary"] is None


def test_with_rules_an_absent_key_is_none_and_an_empty_string_stays_empty():
    raw = _venue("markets_open_kxhighny.json")["markets"][0]
    raw.pop("rules_primary")
    raw["rules_secondary"] = ""
    got = parse_market_listing(raw, with_rules=True)
    assert got["rules_primary"] is None
    assert got["rules_secondary"] == ""  # "" is the venue's value, not an absence


def test_get_markets_with_rules_reaches_the_parser_and_the_default_does_not():
    """Same endpoint and parser as the NFL prop capture, NOT an NFL sample."""
    page = dict(_venue("markets_open_kxhighny.json"), cursor="")

    async def run(**kw):
        client = _client({"/markets": page})
        try:
            return await client.get_markets(series_ticker="KXHIGHNY", status="open", **kw)
        finally:
            await client.close()

    opted = asyncio.run(run(with_rules=True))
    default = asyncio.run(run())
    assert [m["rules_primary"] for m in opted] == [m["rules_primary"] for m in page["markets"]]
    assert [m["rules_secondary"] for m in opted] == [m["rules_secondary"] for m in page["markets"]]
    assert default == [_FROZEN_DEFAULT_LISTING[m["ticker"]] for m in page["markets"]]


def test_get_market_with_rules_reaches_the_parser_and_the_default_does_not():
    body = _venue("market_single.json")

    async def run(**kw):
        client = _client({f"/markets/{TICKER}": body})
        try:
            return await client.get_market(TICKER, **kw)
        finally:
            await client.close()

    assert asyncio.run(run(with_rules=True))["rules_primary"] == body["market"]["rules_primary"]
    assert "rules_primary" not in asyncio.run(run())


def test_with_custom_strike_adds_only_the_venues_outcome_terms():
    """Opt-in, like ``with_rules``: the default stays the frozen shape, and the flag adds
    exactly ``custom_strike``, a copy of the venue's object (KXFEDDECISION-…-H25 read
    ``{"Hike": "25"}`` on 2026-11-28), or None when the venue sent none or a non-object."""
    raw = _venue("markets_open_kxhighny.json")["markets"][0]
    frozen = _FROZEN_DEFAULT_LISTING[raw["ticker"]]
    assert "custom_strike" not in parse_market_listing(raw)
    got = parse_market_listing(raw, with_custom_strike=True)
    assert set(got) - set(frozen) == {"custom_strike"}
    assert got["custom_strike"] is None  # a weather bracket carries no custom strike
    terms = {"Hike": "25"}
    got = parse_market_listing({**raw, "custom_strike": terms}, with_custom_strike=True)
    assert got["custom_strike"] == terms and got["custom_strike"] is not terms
    assert (
        parse_market_listing({**raw, "custom_strike": "25"}, with_custom_strike=True)[
            "custom_strike"
        ]
        is None
    )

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


def test_a_level_under_one_whole_contract_is_dropped_and_a_fraction_floors():
    book = parse_orderbook(
        {
            "orderbook_fp": {
                "yes_dollars": [["0.4000", "2.75"], ["0.4100", "0.40"]],
                "no_dollars": [["0.5500", "1.00"]],
            }
        },
        TICKER,
    )
    # 0.40 contract at 41c cannot fill a whole-contract order: the touch is 40c x 2.
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_bids] == [(40, 2)]
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_asks] == [(45, 1)]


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


@pytest.mark.parametrize("drop", ["last_price_dollars", "volume_fp", "open_interest_fp"])
def test_the_contract_missing_a_field_raises(drop):
    market = _market()
    market.pop(drop)
    with pytest.raises(_error()):
        parse_contract(market)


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
    books: list = []
    ws = _ws(on_orderbook=books)
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot.json")))
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert book is not None and books
    # yes_dollars_fp 0.08 x 300, 0.22 x 333; no_dollars_fp 0.54 x 20, 0.56 x 146 (no-leg).
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_bids] == [(22, 333), (8, 300)]
    assert [(lv.price_cents, lv.quantity) for lv in book.yes_asks] == [(44, 146), (46, 20)]


def test_the_ws_delta_frame_applies_price_dollars_and_delta_fp():
    ws = _ws(on_orderbook=[])
    snap = _spec("ws_orderbook_snapshot.json")
    snap["msg"]["yes_dollars_fp"].append(["0.9600", "100.00"])
    ws._handle_message(json.dumps(snap))
    ws._handle_message(json.dumps(_spec("ws_orderbook_delta.json")))  # yes 0.9600 delta -54.00
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert book is not None
    assert (book.yes_bids[0].price_cents, book.yes_bids[0].quantity) == (96, 46)


def test_a_snapshot_side_that_is_absent_is_empty():
    ws = _ws(on_orderbook=[])
    snap = _spec("ws_orderbook_snapshot.json")
    del snap["msg"]["no_dollars_fp"]
    ws._handle_message(json.dumps(snap))
    book = ws.get_orderbook("FED-23DEC-T3.00")
    assert book is not None and book.yes_asks == [] and len(book.yes_bids) == 2


def test_a_snapshot_in_the_removed_shape_leaves_no_book():
    ws = _ws(on_orderbook=[])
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
    ws._handle_message(json.dumps(_spec("ws_orderbook_snapshot.json")))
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
    assert kws.USE_YES_PRICE is False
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
    # The listing's count fields now raise when absent; the quote reads the price fields
    # only, so a missing count can never turn into a quote-sweep failure (the circuit
    # breaker would then age out every installed weather quote).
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

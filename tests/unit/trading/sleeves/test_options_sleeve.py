"""tests/unit/trading/sleeves/test_options_sleeve.py"""

import asyncio
from dataclasses import dataclass as _dc

import pytest

from sibyl.trading.sleeves.options_sleeve import (
    CAPITAL_BASE_CENTS,
    OptionsSleeveLedger,
    SleeveMarkUnavailable,
    SleeveState,
    is_option_symbol,
    load_states,
    mark_sleeve,
    nav_cents,
    save_state,
)


def _entry(request_id, strategy, legs, status="filled", fill_price_cents=0, filled_quantity=1):
    return {
        "timestamp": "2026-07-01T15:00:00+00:00",
        "request_id": request_id,
        "strategy": strategy,
        "underlying": "AAPL",
        "legs": legs,
        "status": status,
        "fill_price_cents": fill_price_cents,
        "filled_quantity": filled_quantity,
        "order_id": f"oid-{request_id}",
        "error": None,
    }


def test_is_option_symbol():
    assert is_option_symbol("AAPL260117C00230000")
    assert not is_option_symbol("AAPL")


def test_single_leg_sell_books_credit_times_multiplier():
    # Sell 2 calls at fill 450¢/share → cash += 450 * 2 * 100 = 90_000¢
    e = _entry(
        "r1",
        "covered_call",
        [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 2, "limit_price_cents": 440}],
        fill_price_cents=450,
        filled_quantity=2,
    )
    states = OptionsSleeveLedger().replay([e])
    s = states["covered_call"]
    assert s.cash_cents == 90_000
    assert s.positions == {"AAPL260117C00230000": -2}


def test_multi_leg_books_per_leg_limit_prices():
    # Iron-condor-style 2-leg: sell put 300¢, buy put 120¢, qty 1 each →
    # cash += 300*100 - 120*100 = 18_000¢ (per-leg LIMIT prices, documented convention)
    e = _entry(
        "r2",
        "iron_condor",
        [
            {"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300},
            {"symbol": "AAPL260117P00190000", "side": "buy", "qty": 1, "limit_price_cents": 120},
        ],
        fill_price_cents=180,
        filled_quantity=1,
    )
    s = OptionsSleeveLedger().replay([e])["iron_condor"]
    assert s.cash_cents == 18_000
    assert s.positions == {"AAPL260117P00200000": -1, "AAPL260117P00190000": 1}


def test_replay_is_idempotent_on_request_id():
    e = _entry(
        "r3",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
        fill_price_cents=300,
    )
    ledger = OptionsSleeveLedger()
    once = ledger.replay([e])
    twice = ledger.replay([e])  # same request_id again → no double book
    assert twice["csp"].cash_cents == once["csp"].cash_cents == 30_000


def test_non_filled_entries_are_skipped():
    e = _entry(
        "r4",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
        status="rejected",
        fill_price_cents=0,
        filled_quantity=0,
    )
    states = OptionsSleeveLedger().replay([e])
    assert "csp" not in states or states["csp"].cash_cents == 0


def test_strategies_isolate():
    e1 = _entry(
        "r5",
        "covered_call",
        [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 1, "limit_price_cents": 450}],
        fill_price_cents=450,
    )
    e2 = _entry(
        "r6",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
        fill_price_cents=300,
    )
    states = OptionsSleeveLedger().replay([e1, e2])
    assert states["covered_call"].cash_cents == 45_000
    assert states["csp"].cash_cents == 30_000
    assert CAPITAL_BASE_CENTS == 1_000_000


def test_partial_fill_books_filled_quantity_not_requested():
    # Request 10, only 4 filled → book 4 × 300¢ × 100 = 120_000¢, position −4
    e = _entry(
        "r7",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 10, "limit_price_cents": 300}],
        status="partial",
        fill_price_cents=300,
        filled_quantity=4,
    )
    s = OptionsSleeveLedger().replay([e])["csp"]
    assert s.cash_cents == 120_000
    assert s.positions == {"AAPL260117P00200000": -4}


# New tests for checkpoint persistence + marking


@_dc
class _Snap:
    bid_price: float
    ask_price: float
    last_price: float


def _snap_fn(quotes):
    async def fn(symbols):
        return {s: quotes[s] for s in symbols if s in quotes}

    return fn


def test_mark_sleeve_mid_quote_times_multiplier():
    # Short 1 call, quote mid = (4.40 + 4.60)/2 = 4.50 → mark 450¢ × 100 = 45_000¢/contract
    s = SleeveState(
        strategy="covered_call", cash_cents=45_000, positions={"AAPL260117C00230000": -1}
    )
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL260117C00230000": _Snap(4.40, 4.60, 4.50)})))
    # NAV = base + cash + (-1 × 45_000) = 1_000_000 + 45_000 - 45_000
    assert nav == 1_000_000
    assert s.marks["AAPL260117C00230000"] == 45_000


def test_mark_sleeve_falls_back_to_saved_mark():
    s = SleeveState(
        strategy="csp",
        cash_cents=30_000,
        positions={"AAPL260117P00200000": -1},
        marks={"AAPL260117P00200000": 28_000},
    )
    nav = asyncio.run(mark_sleeve(s, _snap_fn({})))  # no live quote
    assert nav == 1_000_000 + 30_000 - 28_000


def test_mark_sleeve_raises_when_unmarkable():
    s = SleeveState(strategy="csp", positions={"AAPL260117P00200000": -1})
    with pytest.raises(SleeveMarkUnavailable):
        asyncio.run(mark_sleeve(s, _snap_fn({})))


def test_zero_or_negative_quote_is_unavailable_not_a_zero_mark():
    s = SleeveState(
        strategy="csp",
        positions={"AAPL260117P00200000": -1},
        marks={"AAPL260117P00200000": 28_000},
    )
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL260117P00200000": _Snap(0.0, 0.0, 0.0)})))
    assert nav == 1_000_000 - 28_000  # fell through to saved mark, never marked to 0


def test_checkpoint_roundtrip(tmp_path):
    s = SleeveState(
        strategy="csp",
        cash_cents=30_000,
        positions={"AAPL260117P00200000": -1},
        processed={"r1"},
        marks={"AAPL260117P00200000": 28_000},
    )
    save_state(s, tmp_path)
    loaded = load_states(tmp_path)["csp"]
    assert loaded == s


def test_golden_reconciliation_two_strategies_cent_exact(tmp_path):
    """Two strategies, shared account, multi-day — NAVs match hand arithmetic to the cent.

    Hand ledger (all integer cents):
      covered_call: sell 2 C@450 → cash +90_000; day2 mark C mid 5.00 → 50_000/ct
                    NAV_d2 = 1_000_000 + 90_000 + (−2×50_000) = 990_000
      csp:          sell 1 P@300 → cash +30_000; buy-to-close 1 P@fill 120 → cash −12_000
                    NAV_d2 = 1_000_000 + 18_000 + 0 (flat)     = 1_018_000
    """
    entries = [
        _entry(
            "g1",
            "covered_call",
            [{"symbol": "AAPL260117C00230000", "side": "sell", "qty": 2, "limit_price_cents": 440}],
            fill_price_cents=450,
            filled_quantity=2,
        ),
        _entry(
            "g2",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
            fill_price_cents=300,
        ),
        _entry(
            "g3",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "buy", "qty": 1, "limit_price_cents": 130}],
            fill_price_cents=120,
        ),
    ]
    states = OptionsSleeveLedger().replay(entries)

    @_dc
    class _Snap:
        bid_price: float
        ask_price: float
        last_price: float

    quotes = {"AAPL260117C00230000": _Snap(4.90, 5.10, 5.00)}
    assert asyncio.run(mark_sleeve(states["covered_call"], _snap_fn(quotes))) == 990_000
    assert states["csp"].positions == {}  # closed flat — no marks needed
    assert nav_cents(states["csp"]) == 1_018_000

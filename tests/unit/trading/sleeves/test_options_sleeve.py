"""tests/unit/trading/sleeves/test_options_sleeve.py"""

from sibyl.trading.sleeves.options_sleeve import (
    CAPITAL_BASE_CENTS,
    OptionsSleeveLedger,
    is_option_symbol,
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

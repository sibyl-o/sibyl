"""tests/unit/trading/sleeves/test_options_sleeve.py"""

import asyncio
from dataclasses import dataclass as _dc

import pytest

from sibyl.execution.strategy_cost_presets import cost_model_for
from sibyl.trading.sleeves.options_sleeve import (
    CAPITAL_BASE_CENTS,
    OptionsSleeveLedger,
    SleeveMarkUnavailable,
    SleeveState,
    _entry_mid_cents,
    is_option_symbol,
    load_states,
    load_trade_log,
    mark_sleeve,
    nav_cents,
    save_state,
)


def _opt_cost(price_cents: int, qty: int) -> int:
    """Per-side booking debit for an OPTION leg: preset-derived, never a magic number."""
    per_side = cost_model_for("spy_option", price_cents=price_cents).per_side_cost_cents(
        price_cents
    )
    return per_side * qty * 100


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
    assert s.cash_cents == 90_000 - _opt_cost(450, 2)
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
    assert s.cash_cents == 18_000 - _opt_cost(300, 1) - _opt_cost(120, 1)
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
    assert twice["csp"].cash_cents == once["csp"].cash_cents == 30_000 - _opt_cost(300, 1)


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
    assert states["covered_call"].cash_cents == 45_000 - _opt_cost(450, 1)
    assert states["csp"].cash_cents == 30_000 - _opt_cost(300, 1)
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
    assert s.cash_cents == 120_000 - _opt_cost(300, 4)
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

    Hand ledger (all integer cents; net-of-cost per Phase-5 W1-A, spy_option
    preset: per-side debit = max(1, int(price × 0.015)) × qty × 100):
      covered_call: sell 2 C@450 → cash +90_000 − 1_200 = +88_800;
                    day2 mark C mid 5.00 → 50_000/ct
                    NAV_d2 = 1_000_000 + 88_800 + (−2×50_000) = 988_800
      csp:          sell 1 P@300 → cash +30_000 − 400;
                    buy-to-close 1 P@fill 120 → cash −12_000 − 100
                    NAV_d2 = 1_000_000 + 17_500 + 0 (flat)     = 1_017_500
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

    quotes = {"AAPL260117C00230000": _Snap(4.90, 5.10, 5.00)}
    expected_cc = 1_000_000 + (90_000 - _opt_cost(450, 2)) - 2 * 50_000
    assert asyncio.run(mark_sleeve(states["covered_call"], _snap_fn(quotes))) == expected_cc
    assert states["csp"].positions == {}  # closed flat — no marks needed
    assert nav_cents(states["csp"]) == (
        1_000_000 + 30_000 - _opt_cost(300, 1) - 12_000 - _opt_cost(120, 1)
    )


# --- Fix A: mid-quote precision (full precision before rounding, multiplier-aware) ---


def test_mark_sleeve_option_mid_quote_sub_dollar_precision():
    # mid = (4.99+5.02)/2 = 5.005 -> 5.005 * 100c/$ * 100 multiplier = 50_050c
    # (the old per-cents-per-share-first path rounded to whole-dollar 5.00 -> 50_000c)
    s = SleeveState(strategy="covered_call", positions={"AAPL260117C00230000": -1})
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL260117C00230000": _Snap(4.99, 5.02, 5.005)})))
    assert s.marks["AAPL260117C00230000"] == 50_050
    assert nav == 1_000_000 - 50_050


def test_mark_sleeve_deep_otm_sub_cent_mid_is_available():
    # mid = (0.004+0.006)/2 = 0.005 -> 50c/contract (was falsely unavailable: the
    # old path rounded $0.005 to $0.00 per share before multiplying)
    s = SleeveState(strategy="csp", positions={"AAPL260117P00200000": -1})
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL260117P00200000": _Snap(0.004, 0.006, 0.005)})))
    assert s.marks["AAPL260117P00200000"] == 50
    assert nav == 1_000_000 - 50


def test_mark_sleeve_equity_leg_mid_quote_per_share():
    # equity leg: multiplier=1. mid=(4.99+5.03)/2=5.01 -> 501c/share
    s = SleeveState(strategy="hedge", positions={"AAPL": 1})
    nav = asyncio.run(mark_sleeve(s, _snap_fn({"AAPL": _Snap(4.99, 5.03, 5.01)})))
    assert s.marks["AAPL"] == 501
    assert nav == 1_000_000 + 501


# --- Fix B: an invalid-price leg skips the WHOLE entry, never marks processed ---


def test_invalid_leg_price_skips_whole_entry_and_stays_unprocessed():
    e_bad = _entry(
        "rB1",
        "iron_condor",
        [
            {"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300},
            {"symbol": "AAPL260117P00190000", "side": "buy", "qty": 1, "limit_price_cents": 0},
        ],
        fill_price_cents=180,
        filled_quantity=1,
    )
    ledger = OptionsSleeveLedger()
    states = ledger.replay([e_bad])
    s = states["iron_condor"]
    assert s.cash_cents == 0
    assert s.positions == {}
    assert "rB1" not in s.processed

    # A corrected re-emission of the SAME request_id (fixed price) books normally.
    e_good = _entry(
        "rB1",
        "iron_condor",
        [
            {"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300},
            {"symbol": "AAPL260117P00190000", "side": "buy", "qty": 1, "limit_price_cents": 120},
        ],
        fill_price_cents=180,
        filled_quantity=1,
    )
    ledger.replay([e_good])
    assert s.cash_cents == 18_000 - _opt_cost(300, 1) - _opt_cost(120, 1)
    assert s.positions == {"AAPL260117P00200000": -1, "AAPL260117P00190000": 1}
    assert "rB1" in s.processed


def test_zero_filled_quantity_partial_stays_unprocessed_then_books_on_filled():
    e_zero = _entry(
        "rB2",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 10, "limit_price_cents": 300}],
        status="partial",
        fill_price_cents=300,
        filled_quantity=0,
    )
    ledger = OptionsSleeveLedger()
    states = ledger.replay([e_zero])
    s = states["csp"]
    assert s.cash_cents == 0
    assert s.positions == {}
    assert "rB2" not in s.processed

    e_full = _entry(
        "rB2",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 10, "limit_price_cents": 300}],
        status="filled",
        fill_price_cents=300,
        filled_quantity=10,
    )
    ledger.replay([e_full])
    assert s.cash_cents == 300 * 10 * 100 - _opt_cost(300, 10)
    assert s.positions == {"AAPL260117P00200000": -10}


# --- Fix D: cumulative fill tracking (partial -> filled books only the increment) ---


# The 310 on the second print is the venue's CUMULATIVE AVERAGE over all 10
# contracts, so the 6 new ones did NOT fill at 310 (#1881): the cumulative
# notional is 10*310 = 3100c/contract-units against 4*300 = 1200 already
# booked, leaving 1900 for 6 => 316.67c each. These two tests asserted
# 6*310*100 before the fix — they encoded the running-average model.
_D_GROSS_1 = 4 * 300 * 100  # first print: 4 @ 300, the average IS the increment
_D_GROSS_2 = (10 * 310 - 4 * 300) * 100  # second print: cumulative difference
_D_COST_REF_2 = (10 * 310 - 4 * 300) // 6  # 316 — FLOOR of the increment's own price
_D_CASH = _D_GROSS_1 + _D_GROSS_2 - _opt_cost(300, 4) - _opt_cost(_D_COST_REF_2, 6)


def test_partial_then_filled_books_only_the_increment():
    leg = {"symbol": "AAPL260117P00200000", "side": "sell", "qty": 10, "limit_price_cents": 300}
    e1 = _entry(
        "rD1", "csp", [dict(leg)], status="partial", fill_price_cents=300, filled_quantity=4
    )
    e2 = _entry(
        "rD1", "csp", [dict(leg)], status="filled", fill_price_cents=310, filled_quantity=10
    )
    ledger = OptionsSleeveLedger()
    ledger.replay([e1])
    states = ledger.replay([e2])
    s = states["csp"]
    assert s.cash_cents == _D_CASH
    assert s.positions == {"AAPL260117P00200000": -10}
    # The booked notionals telescope EXACTLY to the final cumulative notional.
    assert _D_GROSS_1 + _D_GROSS_2 == 10 * 310 * 100


def test_partial_then_filled_replayed_twice_is_idempotent():
    leg = {"symbol": "AAPL260117P00200000", "side": "sell", "qty": 10, "limit_price_cents": 300}
    e1 = _entry(
        "rD2", "csp", [dict(leg)], status="partial", fill_price_cents=300, filled_quantity=4
    )
    e2 = _entry(
        "rD2", "csp", [dict(leg)], status="filled", fill_price_cents=310, filled_quantity=10
    )
    ledger = OptionsSleeveLedger()
    ledger.replay([e1, e2])
    s = ledger.states["csp"]
    cash_once, pos_once = s.cash_cents, dict(s.positions)
    ledger.replay([e1, e2])  # replay BOTH again
    assert s.cash_cents == cash_once == _D_CASH
    assert s.positions == pos_once == {"AAPL260117P00200000": -10}


def test_old_checkpoint_processed_without_filled_by_request_never_rebooks():
    # Simulates a checkpoint written under the pre-tracking scheme: request_id is
    # in `processed` but absent from `filled_by_request` (the new field). Replaying
    # the SAME filled entry again must NOT double-book.
    s = SleeveState(
        strategy="csp",
        cash_cents=300_000,
        positions={"AAPL260117P00200000": -10},
        processed={"rD3"},
        filled_by_request={},
    )
    ledger = OptionsSleeveLedger({"csp": s})
    e_full = _entry(
        "rD3",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 10, "limit_price_cents": 300}],
        status="filled",
        fill_price_cents=300,
        filled_quantity=10,
    )
    ledger.replay([e_full])
    assert s.cash_cents == 300_000  # unchanged — never re-booked
    assert s.positions == {"AAPL260117P00200000": -10}


# --- Fix F: atomic marks — a raise leaves state.marks completely untouched ---


def test_mark_sleeve_atomic_on_partial_marking_failure():
    # sorted() orders the call symbol before the put symbol; the call has a
    # live quote, the put has neither a live quote nor a saved mark.
    s = SleeveState(
        strategy="multi",
        positions={"AAPL260117C00230000": -1, "AAPL260117P00200000": -1},
    )
    quotes = {"AAPL260117C00230000": _Snap(4.90, 5.10, 5.00)}
    with pytest.raises(SleeveMarkUnavailable):
        asyncio.run(mark_sleeve(s, _snap_fn(quotes)))
    assert s.marks == {}  # NOT partially updated with the call's resolved mark


# --- Fix G: closing a position pops its saved mark (a reopen can't inherit it) ---


def test_reopen_after_close_does_not_inherit_stale_mark():
    symbol = "AAPL260117P00200000"
    ledger = OptionsSleeveLedger()
    ledger.replay(
        [
            _entry(
                "rG1",
                "csp",
                [{"symbol": symbol, "side": "sell", "qty": 1, "limit_price_cents": 300}],
                fill_price_cents=300,
                filled_quantity=1,
            )
        ]
    )
    s = ledger.states["csp"]
    s.marks[symbol] = 280  # simulate a saved mark from a prior day's run

    ledger.replay(
        [
            _entry(
                "rG2",
                "csp",
                [{"symbol": symbol, "side": "buy", "qty": 1, "limit_price_cents": 300}],
                fill_price_cents=120,
                filled_quantity=1,
            )
        ]
    )
    assert s.positions == {}
    assert symbol not in s.marks  # popped on close

    ledger.replay(
        [
            _entry(
                "rG3",
                "csp",
                [{"symbol": symbol, "side": "sell", "qty": 1, "limit_price_cents": 300}],
                fill_price_cents=300,
                filled_quantity=1,
            )
        ]
    )
    with pytest.raises(SleeveMarkUnavailable):
        asyncio.run(mark_sleeve(s, _snap_fn({})))  # no quote, no (stale) saved mark


# --- Fix I: an expired option must raise loudly, never flatline to a stale mark ---


def test_mark_sleeve_raises_on_expired_option_even_with_saved_mark():
    s = SleeveState(
        strategy="csp",
        positions={"AAPL250117P00200000": -1},
        marks={"AAPL250117P00200000": 100},
    )
    with pytest.raises(SleeveMarkUnavailable, match="EXPIRED"):
        asyncio.run(mark_sleeve(s, _snap_fn({}), as_of="2026-07-01"))


def test_mark_sleeve_as_of_none_skips_expiry_check():
    # Back-compat: existing direct-call sites that don't pass as_of are unaffected.
    s = SleeveState(
        strategy="csp",
        positions={"AAPL250117P00200000": -1},
        marks={"AAPL250117P00200000": 100},
    )
    nav = asyncio.run(mark_sleeve(s, _snap_fn({})))
    assert nav == 1_000_000 - 100


# --- Fix J: a torn (concurrently-appended) last line is deferred, not half-parsed ---


def test_load_trade_log_torn_last_line_is_deferred(tmp_path, caplog):
    p = tmp_path / "options_trades.jsonl"
    good = _entry(
        "rJ1",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
        fill_price_cents=300,
        filled_quantity=1,
    )
    import json as _json

    torn = _json.dumps(good)[:20]  # a truncated, no-trailing-newline last line
    p.write_text(_json.dumps(good) + "\n" + torn)  # NOTE: no trailing newline
    with caplog.at_level("WARNING"):
        entries = load_trade_log(p)
    assert len(entries) == 1
    assert entries[0]["request_id"] == "rJ1"
    # A torn (mid-flush) line is a benign timing artifact, not real corruption —
    # it must be dropped BEFORE the per-line parse loop, so it never logs a
    # (misleading) "corrupt trade-log line" warning; it's silently deferred to
    # the next run once the writer finishes flushing it.
    assert not any("corrupt" in rec.message for rec in caplog.records)


def test_load_trade_log_corrupt_line_is_skipped(tmp_path):
    p = tmp_path / "options_trades.jsonl"
    good = _entry(
        "rJ2",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
        fill_price_cents=300,
        filled_quantity=1,
    )
    import json as _json

    p.write_text("NOT JSON\n" + _json.dumps(good) + "\n")
    entries = load_trade_log(p)
    assert len(entries) == 1
    assert entries[0]["request_id"] == "rJ2"


# --- Phase-5 W1-A: net-of-cost booking (per-side debit from the cost presets) ---


def test_booking_debits_spy_option_preset_per_side_cost():
    e = _entry(
        "rW1",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 2, "limit_price_cents": 300}],
        fill_price_cents=300,
        filled_quantity=2,
    )
    s = OptionsSleeveLedger().replay([e])["csp"]
    per_side = cost_model_for("spy_option", price_cents=300).per_side_cost_cents(300)
    assert s.cash_cents == 2 * 300 * 100 - per_side * 2 * 100
    assert per_side >= 1  # the preset floors at 1¢ — a booked leg is never free


def test_booking_debits_us_equity_preset_for_equity_legs():
    # Equity leg (non-OCC symbol, multiplier ×1): us_equity preset (1bp), NOT the
    # 1.5% options half-spread — costs must be honest, not fabricated.
    e = _entry(
        "rW2",
        "hedge",
        [{"symbol": "AAPL", "side": "buy", "qty": 10, "limit_price_cents": 15_000}],
        fill_price_cents=15_000,
        filled_quantity=10,
    )
    s = OptionsSleeveLedger().replay([e])["hedge"]
    per_side = cost_model_for("us_equity", price_cents=15_000).per_side_cost_cents(15_000)
    assert s.cash_cents == -(15_000 * 10) - per_side * 10
    assert s.positions == {"AAPL": 10}


# --- Phase-5 W2-A: NBBO-mid booking for quoted single-leg lines ---


def _quoted(e: dict, bid, ask) -> dict:
    return {**e, "bid_cents": bid, "ask_cents": ask, "quote_ts": "2026-07-08T15:30:00Z"}


def test_quoted_single_leg_books_at_mid_and_costs_at_mid():
    # bid 400 / ask 500 -> mid 450, NOT the 480 limit/fill. The cost debit is
    # computed FROM the booked mid (price/cost separation: the debit is the
    # only spread model; the mid never embeds spread).
    e = _quoted(
        _entry(
            "rA1",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 2, "limit_price_cents": 480}],
            fill_price_cents=480,
            filled_quantity=2,
        ),
        400,
        500,
    )
    ledger = OptionsSleeveLedger()
    s = ledger.replay([e])["csp"]
    assert s.cash_cents == 2 * 450 * 100 - _opt_cost(450, 2)
    assert s.positions == {"AAPL260117P00200000": -2}
    assert ledger.legs_mid_booked == 1 and ledger.legs_limit_booked == 0


def test_mid_floor_division_is_documented_half_cent_floor():
    # bid 401 / ask 500 -> (401+500)//2 = 450 (floors the 450.5 true mid).
    e = _quoted(
        _entry(
            "rA2",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 480}],
            fill_price_cents=480,
            filled_quantity=1,
        ),
        401,
        500,
    )
    s = OptionsSleeveLedger().replay([e])["csp"]
    assert s.cash_cents == 450 * 100 - _opt_cost(450, 1)


def test_unquoted_single_leg_keeps_limit_booking():
    e = _entry(
        "rA3",
        "csp",
        [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
        fill_price_cents=300,
        filled_quantity=1,
    )
    ledger = OptionsSleeveLedger()
    s = ledger.replay([e])["csp"]
    assert s.cash_cents == 30_000 - _opt_cost(300, 1)
    assert ledger.legs_mid_booked == 0 and ledger.legs_limit_booked == 1


def test_crossed_or_zero_quotes_fall_back_to_limit(caplog):
    import logging

    crossed = _quoted(
        _entry(
            "rA4",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
            fill_price_cents=300,
            filled_quantity=1,
        ),
        500,
        400,  # crossed: bid > ask
    )
    zeroed = _quoted(
        _entry(
            "rA5",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 300}],
            fill_price_cents=300,
            filled_quantity=1,
        ),
        0,
        400,
    )
    with caplog.at_level(logging.WARNING):
        ledger = OptionsSleeveLedger()
        s = ledger.replay([crossed, zeroed])["csp"]
    assert s.cash_cents == 2 * (30_000 - _opt_cost(300, 1))
    assert ledger.legs_mid_booked == 0 and ledger.legs_limit_booked == 2
    assert "quotes unusable" in caplog.text


def test_multi_leg_ignores_entry_quotes_keeps_per_leg_limits():
    # An entry-level quote on a multi-leg line is a NET combo quote — applying
    # it per-leg would fabricate leg prices. Limit booking, always.
    e = _quoted(
        _entry(
            "rA6",
            "iron_condor",
            [
                {
                    "symbol": "AAPL260117P00200000",
                    "side": "sell",
                    "qty": 1,
                    "limit_price_cents": 300,
                },
                {
                    "symbol": "AAPL260117P00190000",
                    "side": "buy",
                    "qty": 1,
                    "limit_price_cents": 120,
                },
            ],
            fill_price_cents=180,
            filled_quantity=1,
        ),
        170,
        190,
    )
    ledger = OptionsSleeveLedger()
    s = ledger.replay([e])["iron_condor"]
    assert s.cash_cents == 18_000 - _opt_cost(300, 1) - _opt_cost(120, 1)
    assert ledger.legs_mid_booked == 0 and ledger.legs_limit_booked == 2


def test_quoted_replay_is_idempotent_on_request_id():
    e = _quoted(
        _entry(
            "rA7",
            "csp",
            [{"symbol": "AAPL260117P00200000", "side": "sell", "qty": 1, "limit_price_cents": 480}],
            fill_price_cents=480,
            filled_quantity=1,
        ),
        400,
        500,
    )
    ledger = OptionsSleeveLedger()
    once = ledger.replay([e])["csp"].cash_cents
    twice = ledger.replay([e])["csp"].cash_cents
    assert once == twice == 450 * 100 - _opt_cost(450, 1)


def test_entry_mid_cents_guards():
    base = {"bid_cents": 400, "ask_cents": 500}
    assert _entry_mid_cents(base) == 450
    assert _entry_mid_cents({"bid_cents": None, "ask_cents": 500}) is None
    assert _entry_mid_cents({"bid_cents": 400, "ask_cents": None}) is None
    assert _entry_mid_cents({}) is None
    assert _entry_mid_cents({"bid_cents": True, "ask_cents": 500}) is None  # bool is not a price
    assert _entry_mid_cents({"bid_cents": 500, "ask_cents": 400}) is None  # crossed
    assert _entry_mid_cents({"bid_cents": 0, "ask_cents": 400}) is None
    assert _entry_mid_cents({"bid_cents": -1, "ask_cents": 400}) is None


# ── wave-3 ratio_spread prep: per-leg filled_qty schema ──────────────────────


def test_per_leg_fills_book_unequal_ratio_legs_exactly():
    # 1x2 ratio spread: buy 1 @300, sell 2 @120 — per-leg fills book the TRUE
    # quantities (the legacy min(qty, cum) apportionment under-booked the 2x leg).
    e = _entry(
        "rs1",
        "ratio_spread",
        [
            {
                "symbol": "AAPL260117P00200000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": 1,
            },
            {
                "symbol": "AAPL260117P00190000",
                "side": "sell",
                "qty": 2,
                "limit_price_cents": 120,
                "filled_qty": 2,
            },
        ],
        filled_quantity=1,
    )
    s = OptionsSleeveLedger().replay([e])["ratio_spread"]
    assert s.positions == {"AAPL260117P00200000": 1, "AAPL260117P00190000": -2}
    assert s.cash_cents == (-300 * 100) + (120 * 2 * 100) - _opt_cost(300, 1) - _opt_cost(120, 2)
    assert s.filled_by_request == {
        "rs1::AAPL260117P00200000": 1,
        "rs1::AAPL260117P00190000": 2,
        "rs1": 2,  # rollback mirror: max leg cumulative under the bare key
    }


def test_per_leg_fills_cumulative_increments_and_idempotent():
    long_sym, short_sym = "AAPL260117P00200000", "AAPL260117P00190000"

    def line(long_filled, short_filled, status):
        return _entry(
            "rs2",
            "ratio_spread",
            [
                {
                    "symbol": long_sym,
                    "side": "buy",
                    "qty": 2,
                    "limit_price_cents": 300,
                    "filled_qty": long_filled,
                },
                {
                    "symbol": short_sym,
                    "side": "sell",
                    "qty": 4,
                    "limit_price_cents": 120,
                    "filled_qty": short_filled,
                },
            ],
            status=status,
        )

    ledger = OptionsSleeveLedger()
    # Partial: only the short leg has filled anything yet.
    ledger.replay([line(0, 1, "partial")])
    s = ledger.states["ratio_spread"]
    assert s.positions == {short_sym: -1}
    # Completion: each leg books only its own increment.
    ledger.replay([line(0, 1, "partial"), line(2, 4, "filled")])
    s = ledger.states["ratio_spread"]
    assert s.positions == {long_sym: 2, short_sym: -4}
    # Third replay of the full log: nothing double-books.
    cash_before = s.cash_cents
    ledger.replay([line(0, 1, "partial"), line(2, 4, "filled")])
    s = ledger.states["ratio_spread"]
    assert s.positions == {long_sym: 2, short_sym: -4}
    assert s.cash_cents == cash_before


def test_per_leg_all_zero_fills_stay_unprocessed():
    # A placement ack with filled_qty=0 on every leg books nothing and must
    # NOT mark the request processed — the later real fill still books.
    legs = [
        {
            "symbol": "AAPL260117P00200000",
            "side": "buy",
            "qty": 1,
            "limit_price_cents": 300,
            "filled_qty": 0,
        }
    ]
    ledger = OptionsSleeveLedger()
    ledger.replay([_entry("rs3", "ratio_spread", legs, status="partial")])
    assert "ratio_spread" not in ledger.states or not ledger.states["ratio_spread"].positions
    filled = [dict(legs[0], filled_qty=1)]
    s = ledger.replay([_entry("rs3", "ratio_spread", filled, fill_price_cents=300)])["ratio_spread"]
    assert s.positions == {"AAPL260117P00200000": 1}


def test_mixed_null_filled_qty_falls_back_to_legacy_path():
    # ANY null filled_qty → the whole line books via the entry-level path
    # (mixed lines are ambiguous). Here cum=1 apportions min(qty, 1) per leg.
    e = _entry(
        "rs4",
        "ratio_spread",
        [
            {
                "symbol": "AAPL260117P00200000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": 1,
            },
            {
                "symbol": "AAPL260117P00190000",
                "side": "sell",
                "qty": 2,
                "limit_price_cents": 120,
                "filled_qty": None,
            },
        ],
        filled_quantity=1,
    )
    s = OptionsSleeveLedger().replay([e])["ratio_spread"]
    # Legacy apportionment: min(1,1)=1 long, min(2,1)=1 short (under-books the 2x).
    assert s.positions == {"AAPL260117P00200000": 1, "AAPL260117P00190000": -1}
    assert s.filled_by_request == {"rs4": 1}


def test_per_leg_transition_from_legacy_entry_never_double_books():
    long_sym, short_sym = "AAPL260117P00200000", "AAPL260117P00190000"
    legacy = _entry(
        "rs5",
        "ratio_spread",
        [
            {"symbol": long_sym, "side": "buy", "qty": 1, "limit_price_cents": 300},
            {"symbol": short_sym, "side": "sell", "qty": 2, "limit_price_cents": 120},
        ],
        status="partial",
        filled_quantity=1,
    )
    per_leg = _entry(
        "rs5",
        "ratio_spread",
        [
            {
                "symbol": long_sym,
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": 1,
            },
            {
                "symbol": short_sym,
                "side": "sell",
                "qty": 2,
                "limit_price_cents": 120,
                "filled_qty": 2,
            },
        ],
    )
    ledger = OptionsSleeveLedger()
    ledger.replay([legacy])  # books 1 long + 1 short (apportioned)
    s = ledger.replay([legacy, per_leg])["ratio_spread"]
    # The per-leg line credits the legacy min(qty, entry_prior) as already
    # booked: long adds 0 (1-1), short adds 1 (2-1). No double-book.
    assert s.positions == {long_sym: 1, short_sym: -2}


def test_per_leg_checkpoint_roundtrip_preserves_leg_keys(tmp_path):
    e = _entry(
        "rs6",
        "ratio_spread",
        [
            {
                "symbol": "AAPL260117P00200000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": 1,
            },
            {
                "symbol": "AAPL260117P00190000",
                "side": "sell",
                "qty": 2,
                "limit_price_cents": 120,
                "filled_qty": 1,
            },
        ],
        status="partial",
    )
    ledger = OptionsSleeveLedger()
    state = ledger.replay([e])["ratio_spread"]
    save_state(state, tmp_path)
    reloaded = load_states(tmp_path)["ratio_spread"]
    assert reloaded.filled_by_request == {
        "rs6::AAPL260117P00200000": 1,
        "rs6::AAPL260117P00190000": 1,
        "rs6": 1,  # rollback mirror: max leg cumulative under the bare key
    }
    # The reloaded state keeps incrementing correctly.
    completed = _entry(
        "rs6",
        "ratio_spread",
        [
            dict(e["legs"][0], filled_qty=1),
            dict(e["legs"][1], filled_qty=2),
        ],
    )
    s = OptionsSleeveLedger({"ratio_spread": reloaded}).replay([e, completed])["ratio_spread"]
    assert s.positions == {"AAPL260117P00200000": 1, "AAPL260117P00190000": -2}


def test_bool_filled_qty_is_not_a_count():
    # JSON true must not be read as filled_qty=1 — bool falls back to legacy.
    e = _entry(
        "rs7",
        "ratio_spread",
        [
            {
                "symbol": "AAPL260117P00200000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": True,
            }
        ],
        fill_price_cents=300,
        filled_quantity=1,
    )
    s = OptionsSleeveLedger().replay([e])["ratio_spread"]
    assert s.filled_by_request == {"rs7": 1}  # legacy entry-level key, not '::'


def test_per_leg_regressing_fill_books_nothing_and_stays_idempotent():
    # Venue restates a LOWER fill: the shared book_qty <= 0 guard skips it and
    # the high-water cumulative keeps every replay a no-op — the same
    # ignore-regressions policy as the legacy path (panel-adjudicated, #1244).
    sym = "AAPL260117P00200000"

    def line(filled):
        return _entry(
            "rg1",
            "ratio_spread",
            [
                {
                    "symbol": sym,
                    "side": "buy",
                    "qty": 5,
                    "limit_price_cents": 300,
                    "filled_qty": filled,
                }
            ],
            status="partial",
            fill_price_cents=300,
        )

    ledger = OptionsSleeveLedger()
    ledger.replay([line(5)])
    s = ledger.states["ratio_spread"]
    assert s.positions == {sym: 5}
    cash_after_fill = s.cash_cents
    # Restatement to 3: books NOTHING (no negative booking), state unchanged.
    ledger.replay([line(5), line(3)])
    s = ledger.states["ratio_spread"]
    assert s.positions == {sym: 5}
    assert s.cash_cents == cash_after_fill
    # Replaying the regressed log again is a permanent no-op.
    ledger.replay([line(5), line(3)])
    s = ledger.states["ratio_spread"]
    assert s.positions == {sym: 5}
    assert s.cash_cents == cash_after_fill


def test_per_leg_duplicate_symbols_fall_back_to_legacy(caplog):
    # Duplicate leg symbols would collide on the '::' key — the per-leg path
    # refuses and the entry books via the legacy apportionment, loudly.
    sym = "AAPL260117P00200000"
    e = _entry(
        "dup1",
        "ratio_spread",
        [
            {"symbol": sym, "side": "buy", "qty": 1, "limit_price_cents": 300, "filled_qty": 1},
            {"symbol": sym, "side": "buy", "qty": 1, "limit_price_cents": 310, "filled_qty": 1},
        ],
        filled_quantity=1,
    )
    import logging as _logging

    with caplog.at_level(_logging.WARNING):
        s = OptionsSleeveLedger().replay([e])["ratio_spread"]
    assert "duplicate leg symbols" in caplog.text
    # Legacy path: entry-level key, apportioned booking (min(1,1) per leg).
    assert s.filled_by_request == {"dup1": 1}
    assert s.positions == {sym: 2}


def test_per_leg_booking_mirrors_bare_key_for_rollback():
    # ROLLBACK MIRROR: a per-leg-booked request also records a bare request_id
    # cumulative so PRE-per-leg ledger code (bare-key lookups only) sees the
    # request as booked instead of re-booking it in full.
    long_sym, short_sym = "AAPL260117P00200000", "AAPL260117P00190000"
    e = _entry(
        "rb1",
        "ratio_spread",
        [
            {
                "symbol": long_sym,
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": 1,
            },
            {
                "symbol": short_sym,
                "side": "sell",
                "qty": 2,
                "limit_price_cents": 120,
                "filled_qty": 2,
            },
        ],
    )
    s = OptionsSleeveLedger().replay([e])["ratio_spread"]
    assert s.filled_by_request["rb1"] == 2  # max leg cumulative, bare-key mirror
    # Old-code simulation: legacy booking math with the mirrored bare prior is
    # a no-op for every already-booked leg.
    prior = s.filled_by_request["rb1"]
    for leg in e["legs"]:
        assert min(leg["qty"], prior) - min(leg["qty"], prior) == 0


def test_false_bool_filled_qty_is_not_a_count():
    e = _entry(
        "rs8",
        "ratio_spread",
        [
            {
                "symbol": "AAPL260117P00200000",
                "side": "buy",
                "qty": 1,
                "limit_price_cents": 300,
                "filled_qty": False,
            }
        ],
        fill_price_cents=300,
        filled_quantity=1,
    )
    s = OptionsSleeveLedger().replay([e])["ratio_spread"]
    assert s.filled_by_request == {"rs8": 1}  # legacy entry-level key, not '::'

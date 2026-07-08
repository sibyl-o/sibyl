"""OCaml Trade_log lines replay correctly through the Python sleeve ledger.

Golden fixture = the exact JSON shape ocaml/lib/trading/trade_log.ml emits.
Booking expectation: single-leg entry, status="filled", filled_quantity=0
-> legacy fallback books FULL qty at fill_price_cents (limit-price booking).
"""

import json

from sibyl.execution.strategy_cost_presets import cost_model_for
from sibyl.trading.sleeves.options_sleeve import (
    CAPITAL_BASE_CENTS,
    OptionsSleeveLedger,
    load_trade_log,
    nav_cents,
)


def _opt_cost(price_cents: int, qty: int) -> int:
    per_side = cost_model_for("spy_option", price_cents=price_cents).per_side_cost_cents(
        price_cents
    )
    return per_side * qty * 100


_OCAML_LINE = {
    "timestamp": "2026-07-07T15:30:00.000000Z",
    "request_id": "srv-abc-123",
    "strategy": "vrp_harvest",
    "underlying": "SPY",
    "legs": [{"symbol": "SPY260821P00450000", "side": "sell", "qty": 2, "limit_price_cents": 185}],
    "status": "filled",
    "fill_price_cents": 185,
    "filled_quantity": 0,  # async Alpaca fill -> legacy full-qty fallback
    "order_id": "srv-abc-123",
    "error": None,
}


def test_ocaml_tap_line_books_full_qty_at_limit(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    assert set(states) == {"vrp_harvest"}
    s = states["vrp_harvest"]
    # sell 2 contracts @185c x100 multiplier -> +37_000 cents cash − per-side cost
    # debit (Phase-5 W1-A net-of-cost booking), -2 position
    assert s.cash_cents == 2 * 185 * 100 - _opt_cost(185, 2)
    assert s.positions == {"SPY260821P00450000": -2}
    s.marks["SPY260821P00450000"] = 185 * 100
    assert nav_cents(s) == CAPITAL_BASE_CENTS + 37_000 - _opt_cost(185, 2) - 2 * 18_500


def test_ocaml_tap_line_is_idempotent(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE) + "\n" + json.dumps(_OCAML_LINE) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    assert states["vrp_harvest"].positions == {"SPY260821P00450000": -2}


# Phase-5 W1-C: the OCaml emitter now inserts nullable bid_cents/ask_cents/quote_ts
# between order_id and error (quote_ts = Time_float.to_string_iso8601_basic, UTC).
_OCAML_LINE_W1C = dict(
    _OCAML_LINE, bid_cents=180, ask_cents=190, quote_ts="2026-07-08T15:30:00.000000Z"
)


def test_ocaml_tap_line_with_nbbo_fields_replays(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE_W1C) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    s = states["vrp_harvest"]
    assert s.positions == {"SPY260821P00450000": -2}
    # W2-A: this fixture's mid (180+190)//2 = 185 EQUALS its fill/limit, so the
    # cash is unchanged from the W1 pin — coincidence pinned on purpose.
    assert s.cash_cents == 2 * 185 * 100 - _opt_cost(185, 2)


# W2-A: asymmetric quotes — the booked price is the MID (190), not the 185 limit,
# and the cost debit is computed from the mid.
_OCAML_LINE_W2A = dict(
    _OCAML_LINE, bid_cents=180, ask_cents=200, quote_ts="2026-07-08T15:30:00.000000Z"
)


def test_ocaml_tap_quoted_line_books_at_mid(tmp_path):
    log = tmp_path / "options_trades.jsonl"
    log.write_text(json.dumps(_OCAML_LINE_W2A) + "\n")
    states = OptionsSleeveLedger().replay(load_trade_log(log))
    s = states["vrp_harvest"]
    assert s.cash_cents == 2 * 190 * 100 - _opt_cost(190, 2)
    assert s.positions == {"SPY260821P00450000": -2}

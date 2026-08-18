"""A short position must not read as a long one.

FAKE-VS-REAL AUDIT FINDING R1 (2026-08-17), verified end-to-end against source
before being fixed.

THE CHAIN:

1. The real clients return a short as MAGNITUDE + SIDE, and say so.
   `src/sibyl/exchanges/public/schemas.py` — *"Whole-share short positions
   (negative quantities) are returned with Side.SELL"*, implemented as
   `qty_int = int(abs(qty_dec))` and `side = Side.SELL if qty_dec < 0`.
   `src/sibyl/exchanges/alpaca/client.py` does the same:
   `qty_float = abs(float(ap.qty))`, `side = Side.BUY if ap.side == "long"`.

2. `src/sibyl/cli/festina_cli.py` built `{p.contract_id: p.quantity}` and
   DISCARDED `p.side`. A -50 short arrives as `quantity=50, side=SELL` and
   becomes `+50` — a long, of the same size.

3. `plan_orders` then treats that as a long count. `executor.py`'s reduce-only
   guard is `sell_qty = min(-diff, current_q)`, whose comment reads "never sell
   more than held". On a short read as long, the guarantee INVERTS: it sells to
   "reduce" a position that is already short, increasing it.

4. `tests/integration/_fakes.py` made this unrepresentable: it hardcodes
   `side=Side.BUY` and filters `if qty > 0`, so no test could construct the
   input that breaks it.

SCOPE, stated honestly: the deployed unit passes `--additive`
(`deploy/systemd-user/sibyl-festina-execute.service`), so the closeout-outside
path is not live, and Festina cannot itself create a short (sells are capped at
the believed holding). The trigger is an externally-created short in a TARGETED
ticker in a shared account. Narrow — but the account is explicitly shared, which
is what `--additive` is for, and the failure is silent and doubles exposure.
"""

from __future__ import annotations

from sibyl.markets.base import Position, Side
from sibyl.trading.festina.executor import plan_orders


def _pos(ticker: str, qty: int, side: Side) -> Position:
    return Position(contract_id=ticker, side=side, quantity=qty, avg_entry_cents=10_000)


def signed_positions(positions: list[Position]) -> dict[str, int]:
    """The conversion under test, mirrored from the CLI call site."""
    from sibyl.cli.festina_cli import _signed_position_map

    return _signed_position_map(positions)


def test_a_SHORT_becomes_a_negative_quantity() -> None:
    """The fix. A -50 short arrives as (50, SELL) and must map to -50."""
    assert signed_positions([_pos("AAPL", 50, Side.SELL)]) == {"AAPL": -50}


def test_a_LONG_is_unchanged() -> None:
    assert signed_positions([_pos("AAPL", 50, Side.BUY)]) == {"AAPL": 50}


def test_closing_a_SHORT_to_zero_BUYS_it_back_rather_than_selling_more() -> None:
    """The headline consequence. Target 0 on a -50 short must BUY 50 to close.

    Before the fix the short read as +50, `diff` came out -50, and the plan
    emitted SELL 50 — taking the position to -100. A reduce-only executor
    doubling the exposure it is meant to reduce.
    """
    plan = plan_orders(
        target_weights={},
        current_positions=signed_positions([_pos("AAPL", 50, Side.SELL)]),
        prices_cents={"AAPL": 10_000},
        capital_dollars=100_000.0,
        closeout_outside_universe=True,
    )
    orders = [o for o in plan.orders if o.ticker == "AAPL"]
    assert orders, "closing a short must emit an order"
    assert orders[0].side == "BUY", f"must BUY to close a short, got {orders[0].side}"
    assert orders[0].quantity == 50


def test_trimming_a_targeted_SHORT_does_not_deepen_it() -> None:
    """The case that survives `--additive`, since it is a TARGETED ticker.

    Before the fix: -50 read as +50, target 20 -> diff -30 -> SELL 30 -> -80.
    """
    plan = plan_orders(
        target_weights={"AAPL": 0.02},
        current_positions=signed_positions([_pos("AAPL", 50, Side.SELL)]),
        prices_cents={"AAPL": 10_000},
        capital_dollars=100_000.0,
        closeout_outside_universe=False,
    )
    sells = [o for o in plan.orders if o.ticker == "AAPL" and o.side == "SELL"]
    assert not sells, f"a short must never be deepened by a rebalance: {sells}"


def test_a_long_is_still_trimmed_normally() -> None:
    """The fix must not break the ordinary path it shares."""
    plan = plan_orders(
        target_weights={"AAPL": 0.02},
        current_positions=signed_positions([_pos("AAPL", 50, Side.BUY)]),
        prices_cents={"AAPL": 10_000},
        capital_dollars=100_000.0,
        closeout_outside_universe=False,
    )
    sells = [o for o in plan.orders if o.ticker == "AAPL" and o.side == "SELL"]
    assert sells and sells[0].quantity == 30, "100k * 2% = 20 shares; 50 - 20 = 30"


def test_mixed_book_keeps_each_sign() -> None:
    got = signed_positions(
        [
            _pos("AAPL", 50, Side.BUY),
            _pos("MSFT", 30, Side.SELL),
            _pos("NVDA", 10, Side.BUY),
        ]
    )
    assert got == {"AAPL": 50, "MSFT": -30, "NVDA": 10}


def test_the_RECONCILER_also_signs_its_exchange_positions() -> None:
    """The SECOND call site, found by grepping for the same pattern rather than
    trusting that the audit had named them all.

    `reconciliation_report.py` compared exchange positions against the INTERNAL
    checkpoint, which is signed by convention (`options_sleeve.py:184` "symbol
    -> signed qty"; `option_intent_ports.py:62`). Taking `.quantity` alone
    compared a signed internal -50 against an unsigned exchange +50 and reported
    a 100-unit mismatch that did not exist — or, on a genuinely drifted short,
    masked a real one. Either way the drift report was lying.
    """
    import inspect

    from sibyl.monitoring import reconciliation_report
    from sibyl.monitoring.reconciliation_report import Side as _ReconSide  # noqa: F401

    src = inspect.getsource(reconciliation_report)
    assert "p.contract_id: p.quantity for p in exchange_positions" not in src, (
        "the unsigned comprehension is back — a short would read as a long "
        "against a signed internal checkpoint"
    )
    assert "-p.quantity if p.side is Side.SELL" in src

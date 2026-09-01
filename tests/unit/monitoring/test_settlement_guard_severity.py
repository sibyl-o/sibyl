"""The settlement guard's predicate is DIRECTIONAL, not "equity".

`record_settlement` refuses when `pos.side in (Side.BUY, Side.SELL)` — a
predicate futures match identically. The message said "equity position", and on
2026-08-29 that misnomer sent an investigation down a false path: three replayed
VXQ26 (a VIX future) settlements in the FUTURES book were read as "a futures
contract contaminating an equities book". The futures book folds clean; the real
drift was elsewhere entirely.

Severity now tracks CONSEQUENCE. A settlement with no quantity and no basis
cannot move realized or cash, and because the ledger is append-only it replays
on EVERY fold, forever — logging it at ERROR daily is how an operator is trained
to ignore ERROR. One that would have moved money stays loud.
"""

from __future__ import annotations

import logging

import pytest

from sibyl.monitoring.pnl_tracker import PnLTracker, Side

_LOGGER = "sibyl.monitoring.pnl_tracker"


def _tracker_with_directional(contract: str, side: Side) -> PnLTracker:
    t = PnLTracker(initial_equity_cents=1_000_000)
    t.record_fill(contract, side, quantity=5, price_cents=50)
    return t


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
def test_a_zero_value_settlement_is_not_an_error(caplog, side):
    """The VXQ26 case: qty=0, price=0, basis=0 — replayed on every fold."""
    t = _tracker_with_directional("VXQ26", side)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        t.record_settlement("VXQ26", True, 0, 0, cost_basis_cents=0)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR], (
        "a numeric no-op that replays forever must not page as ERROR"
    )
    assert any("DIRECTIONAL" in r.getMessage() for r in caplog.records)


def test_a_settlement_that_would_move_money_stays_an_error(caplog):
    """Narrowness check — the downgrade must not mute a real caller bug."""
    t = _tracker_with_directional("AAPL", Side.BUY)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        t.record_settlement("AAPL", True, 5, 50, cost_basis_cents=250)
    errs = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert errs, "a settlement with real quantity on a directional position is a bug"


def test_the_message_names_the_real_predicate_not_equities(caplog):
    """It fires for futures too; claiming "equity" misdirected an investigation."""
    t = _tracker_with_directional("VXQ26", Side.BUY)
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        t.record_settlement("VXQ26", True, 0, 0, cost_basis_cents=0)
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "futures" in msg, "the message must not imply the guard is equities-only"


@pytest.mark.parametrize("side", [Side.BUY, Side.SELL])
def test_the_guard_still_refuses_to_book_anything(side):
    """Behaviour is unchanged: the message/severity moved, the refusal did not."""
    t = _tracker_with_directional("VXQ26", side)
    before = (t._realized_pnl_cents, t._cash_cents)
    t.record_settlement("VXQ26", True, 5, 50, cost_basis_cents=250)
    assert (t._realized_pnl_cents, t._cash_cents) == before

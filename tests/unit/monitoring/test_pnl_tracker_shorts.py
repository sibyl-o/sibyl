"""Short-position accounting in PnLTracker (the futures sign-flip fix, #30).

Closing a SELL short used to realize (exit - entry)*qty — the LONG formula — so a
profitable short (sold high, bought back low) booked a LOSS. The TSMOM futures book
shorts downtrends, so its realized P&L was inverted. These pin the corrected math and
the accounting invariant (cash + open_cost_basis - realized == initial) for shorts.
"""

from __future__ import annotations

import pytest

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

INIT = 10_000_000  # $100k


def _t():
    return PnLTracker(initial_equity_cents=INIT)


class TestShortRealized:
    def test_profitable_short_realizes_gain(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)  # sell high
        t.record_fill("VX", Side.BUY, 1600, 11)  # buy back lower → +40*11
        assert t._realized_pnl_cents == (1640 - 1600) * 11
        assert t.total_equity_cents == INIT + (1640 - 1600) * 11

    def test_losing_short_realizes_loss(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        t.record_fill("VX", Side.BUY, 1700, 11)  # buy back higher → -60*11
        assert t._realized_pnl_cents == (1640 - 1700) * 11

    def test_long_round_trip_unchanged(self):
        # Regression: the long formula must be untouched.
        t = _t()
        t.record_fill("X", Side.BUY, 1600, 5)
        t.record_fill("X", Side.SELL, 1640, 5)
        assert t._realized_pnl_cents == (1640 - 1600) * 5


class TestShortUnrealizedAgreesWithRealized:
    def test_mark_then_close_are_consistent(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        t.update_unrealized_from_market({"VX": 1600})
        marked = t.unrealized_pnl_cents
        assert marked == (1640 - 1600) * 11  # short gains as price falls
        t.record_fill("VX", Side.BUY, 1600, 11)  # close at the marked price
        assert t._realized_pnl_cents == marked  # realized == the unrealized it replaced


class TestAccountingInvariant:
    def test_invariant_holds_while_short_is_open(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0  # was 2×notional (false reconciliation trip) pre-fix

    def test_invariant_through_open_mark_close(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        assert t.check_accounting_consistency() == (True, 0)
        t.update_unrealized_from_market({"VX": 1600})
        assert t.check_accounting_consistency() == (True, 0)
        t.record_fill("VX", Side.BUY, 1600, 11)
        assert t.check_accounting_consistency() == (True, 0)

    def test_invariant_with_added_short_lots(self):
        t = _t()
        t.record_fill("Y", Side.SELL, 100, 3)
        t.record_fill("Y", Side.SELL, 110, 2)
        assert t.check_accounting_consistency() == (True, 0)

    def test_open_cost_basis_is_negative_for_shorts(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        assert t.open_cost_basis_cents() == -(1640 * 11)
        t2 = _t()
        t2.record_fill("X", Side.BUY, 1600, 5)
        assert t2.open_cost_basis_cents() == 1600 * 5  # long stays positive


class TestShortCash:
    def test_short_open_credits_cash(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        # A short RECEIVES proceeds on open (it was debiting before).
        assert t._cash_cents == INIT + 1640 * 11


@pytest.mark.parametrize("side", [Side.YES, Side.NO])
def test_binary_sides_unaffected(side):
    # The fix is gated on Side.SELL; YES/NO accounting is byte-identical.
    t = _t()
    t.record_fill("KC", side, 60, 10)  # open
    assert t._cash_cents == INIT - 60 * 10  # binary open still DEBITS
    assert t.check_accounting_consistency() == (True, 0)


class TestShortEdgeCases:
    def test_partial_then_full_close(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        t.record_fill("VX", Side.BUY, 1600, 4)  # close 4 of 11
        assert t.check_accounting_consistency() == (True, 0)
        assert t._realized_pnl_cents == (1640 - 1600) * 4
        t.record_fill("VX", Side.BUY, 1600, 7)  # close the rest
        assert t.check_accounting_consistency() == (True, 0)
        assert t._realized_pnl_cents == (1640 - 1600) * 11

    def test_multi_lot_fifo_close(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1600, 3)  # lot A (older)
        t.record_fill("VX", Side.SELL, 1700, 2)  # lot B
        t.record_fill("VX", Side.BUY, 1500, 5)  # close all; FIFO matches A then B
        assert t._realized_pnl_cents == (1600 - 1500) * 3 + (1700 - 1500) * 2
        assert t.check_accounting_consistency() == (True, 0)

    def test_flip_long_to_short(self):
        t = _t()
        t.record_fill("X", Side.BUY, 1600, 5)  # open long
        t.record_fill("X", Side.SELL, 1640, 8)  # closes 5 long (+40*5) + opens 3 short
        assert t.check_accounting_consistency() == (True, 0)
        assert t._realized_pnl_cents == (1640 - 1600) * 5
        assert t.open_cost_basis_cents() == -(1640 * 3)  # residual short, negative basis

    def test_flip_short_to_long(self):
        t = _t()
        t.record_fill("X", Side.SELL, 1640, 5)  # open short
        t.record_fill("X", Side.BUY, 1600, 8)  # closes 5 short (+40*5) + opens 3 long
        assert t.check_accounting_consistency() == (True, 0)
        assert t._realized_pnl_cents == (1640 - 1600) * 5
        assert t.open_cost_basis_cents() == 1600 * 3  # residual long, positive basis

    def test_fee_on_short_round_trip(self):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11, fee_cents=50)
        t.record_fill("VX", Side.BUY, 1600, 11, fee_cents=50)
        assert t.check_accounting_consistency() == (True, 0)
        assert t._realized_pnl_cents == (1640 - 1600) * 11 - 100  # gross minus 2 fees

    def test_checkpoint_round_trip_with_short(self, tmp_path):
        t = _t()
        t.record_fill("VX", Side.SELL, 1640, 11)
        path = tmp_path / "ckpt.json"
        t.save_checkpoint(str(path))
        from sibyl.monitoring.pnl_tracker import PnLTracker as _T

        restored = _T.from_checkpoint(str(path))
        assert restored.open_cost_basis_cents() == -(1640 * 11)
        assert restored.check_accounting_consistency() == (True, 0)


class TestPaperStateResidualForShorts:
    def test_disk_state_residual_zero_for_open_short(self):
        from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

        state = {
            "cash_cents": INIT + 1640 * 11,  # short credited cash on open
            "realized_pnl_cents": 0,
            "initial_equity_cents": INIT,
            "positions": {"VX": {"side": "sell", "fills_fifo": [[1640, 11]]}},
        }
        # Was +2×notional (36080) before the disk-state sign fix.
        assert paper_state_residual_cents(state) == 0

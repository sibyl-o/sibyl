"""Futures settlement: close at the settle PRICE, not a binary 0/100¢ payout (#30)."""

from __future__ import annotations

from sibyl.markets.base import Position, Side
from sibyl.markets.paper_client import PaperMarketClient
from sibyl.monitoring.pnl_tracker import PnLTracker

INIT = 10_000_000


class TestTrackerCloseAtPrice:
    def test_close_long_realizes_price_pnl(self):
        t = PnLTracker(initial_equity_cents=INIT)
        t.record_fill("ESM26", Side.BUY, 7000, 2)
        realized = t.close_position_at("ESM26", 7200)  # long gains (settle - entry)
        assert realized == (7200 - 7000) * 2
        assert t.open_position_ids == set()  # position closed, not left open
        assert t.check_accounting_consistency() == (True, 0)

    def test_close_short_realizes_price_pnl(self):
        t = PnLTracker(initial_equity_cents=INIT)
        t.record_fill("VXN26", Side.SELL, 1640, 11)
        realized = t.close_position_at("VXN26", 1600)  # short gains (entry - settle)
        assert realized == (1640 - 1600) * 11
        assert t.open_position_ids == set()
        assert t.check_accounting_consistency() == (True, 0)

    def test_short_settles_at_a_loss_correctly(self):
        t = PnLTracker(initial_equity_cents=INIT)
        t.record_fill("VXN26", Side.SELL, 1640, 11)
        assert t.close_position_at("VXN26", 1720) == (1640 - 1720) * 11  # settle higher → loss

    def test_no_op_for_binary_and_missing(self):
        t = PnLTracker(initial_equity_cents=INIT)
        t.record_fill("KC", Side.YES, 60, 5)  # binary position
        assert t.close_position_at("KC", 70) is None  # YES/NO is not closed this way
        assert t.close_position_at("NOPE", 100) is None  # no open position
        assert t.open_position_ids == {"KC"}  # binary untouched


class TestClientCloseAtPrice:
    def test_removes_position_and_market(self):
        c = PaperMarketClient(initial_balance_cents=100_000_000)
        c.register_contract("NGN26", mid_price_cents=322, real_dollar=True, half_spread_cents=0)
        c._positions["NGN26"] = Position(
            contract_id="NGN26", side=Side.SELL, quantity=10, avg_entry_cents=322
        )
        c.close_position_at("NGN26", 320)
        assert "NGN26" not in c._positions
        assert "NGN26" not in c._markets

    def test_missing_contract_is_noop(self):
        c = PaperMarketClient(initial_balance_cents=100_000_000)
        c.close_position_at("NOPE", 100)  # must not raise

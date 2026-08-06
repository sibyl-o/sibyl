"""Tests for real-time P&L tracker — FIFO matching, settlements, daily tracking."""

from __future__ import annotations

import pytest

from sibyl.markets.base import Position, Side
from sibyl.monitoring.pnl_tracker import PnLConfig, PnLTracker

# ============================================================
# Initialization
# ============================================================


class TestPnLInit:
    def test_initial_state(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        assert tracker.total_equity_cents == 100_000
        assert tracker.realized_pnl_cents == 0
        assert tracker.unrealized_pnl_cents == 0
        assert tracker.daily_pnl_cents == 0
        assert tracker.trade_count == 0
        assert tracker.win_rate == 0.0

    def test_custom_config(self):
        config = PnLConfig(snapshot_interval_seconds=30)
        tracker = PnLTracker(initial_equity_cents=50_000, config=config)
        assert tracker.config.snapshot_interval_seconds == 30


# ============================================================
# Fill processing (FIFO matching)
# ============================================================


class TestFillProcessing:
    def test_buy_reduces_cash(self):
        """Buying YES reduces cash by price × quantity."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        # Cash: 100000 - 60*10 = 99400
        assert tracker._cash_cents == 99_400

    def test_position_fill_lots_exposes_fifo_lots(self):
        """WS-3 panel F1: the settle path reads the FIFO lots to compute a
        MEASURED per-lot entry fee — multi-price accumulation must surface each
        (price, qty) pair, and a flat contract must return []."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 10, 10)
        tracker.record_fill("KXNFL-KC", Side.YES, 50, 10)
        assert tracker.position_fill_lots("KXNFL-KC") == [(10, 10), (50, 10)]
        assert sum(q for _p, q in tracker.position_fill_lots("KXNFL-KC")) == (
            tracker.position_quantity("KXNFL-KC")
        )
        assert tracker.position_fill_lots("KXNFL-UNKNOWN") == []
        # Settlement deletes the position — lots read AFTER are gone, which is
        # exactly why the settle path captures them first.
        tracker.settle_contract("KXNFL-KC", True)
        assert tracker.position_fill_lots("KXNFL-KC") == []

    def test_round_trip_profit(self):
        """Buy YES at 60, YES rises to 70 → close via NO@30 → +10¢/contract profit.

        On binary contracts YES+NO=100¢, so NO@30 means YES=70.
        """
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)  # Buy YES@60
        tracker.record_fill("KXNFL-KC", Side.NO, 30, 10)  # Close: NO@30 → YES=70
        assert tracker.realized_pnl_cents == 100  # (70-60)*10
        assert tracker.trade_count == 1
        assert tracker.win_rate == 1.0

    def test_round_trip_loss(self):
        """Buy YES at 60, close at 50 → -10¢/contract loss."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        tracker.record_fill("KXNFL-KC", Side.NO, 50, 10)
        assert tracker.realized_pnl_cents == -100  # (50-60)*10
        assert tracker.trade_count == 1
        assert tracker.win_rate == 0.0

    def test_fee_defaults_to_zero(self):
        """MEDIUM-4: fee_cents defaults to 0 — existing behavior preserved."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        assert tracker._cash_cents == 99_400  # no fee

    def test_opening_fee_debits_cash_and_realized(self):
        """A fee on an opening fill is an immediate realized cost: it debits
        cash AND reduces realized P&L, so equity is net-of-fees."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10, fee_cents=25)
        # Cash: 100000 - 60*10 - 25 = 99375
        assert tracker._cash_cents == 99_375
        # Fee is realized immediately (a cost), even on an open.
        assert tracker.realized_pnl_cents == -25
        # Equity reflects the fee: 100000 + (-25) + 0 = 99975
        assert tracker.total_equity_cents == 99_975

    def test_closing_fee_reduces_realized_and_cash(self):
        """MEDIUM-4: a fee on a closing fill nets out of realized P&L, so
        the tracker's cash matches a fee-charging broker."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)  # open, no fee
        tracker.record_fill("KXNFL-KC", Side.NO, 30, 10, fee_cents=15)  # close YES@70
        # Realized = (70-60)*10 - 15 fee = 85
        assert tracker.realized_pnl_cents == 85
        # Cash: 99400 (after open) + 70*10=700 proceeds - 15 fee = 100085
        assert tracker._cash_cents == 100_085


class TestAccountingConsistency:
    """The audit's 'loud-failure backstop': cash + open_basis - realized
    == initial holds across every cash flow, so a residual flags exactly the
    bug class where one store is mutated without its counterpart.
    """

    def test_invariant_holds_after_open(self):
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10)
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0

    def test_invariant_holds_after_round_trip(self):
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10)
        t.record_fill("KXNFL-KC", Side.NO, 30, 10)  # close YES@70, +100
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0

    def test_invariant_holds_with_fees(self):
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10, fee_cents=20)
        t.record_fill("KXNFL-KC", Side.NO, 30, 10, fee_cents=15)
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0

    def test_invariant_holds_with_equity_sides(self):
        t = PnLTracker(initial_equity_cents=1_000_000)
        t.record_fill("AAPL", Side.BUY, 18000, 5)  # buy 5 @ $180
        t.record_fill("AAPL", Side.SELL, 18500, 5)  # sell 5 @ $185
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0

    def test_invariant_holds_after_settlement(self):
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10)
        # Settle YES win → (100-60)*10 = +400 realized; cash += 60*10+400.
        t.record_settlement("KXNFL-KC", outcome_yes=True, quantity=10, avg_entry_cents=60)
        ok, residual = t.check_accounting_consistency(tolerance_cents=1)
        assert ok, f"residual={residual}"
        assert t.realized_pnl_cents == 400

    def test_residual_detects_orphaned_cash_mutation(self):
        """Simulate the audit's bug class: cash credited without realized.
        The invariant must flag it."""
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10)
        # Corrupt: settlement credited cash but forgot to book realized.
        t._cash_cents += 1000
        ok, residual = t.check_accounting_consistency()
        assert not ok
        assert residual == 1000

    def test_record_adjustment_preserves_invariant(self):
        """ADR-013 phase 3: record_adjustment books realized + cash in
        lockstep, so the accounting invariant stays exact."""
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_adjustment(5000)
        t.record_adjustment(-2000)
        assert t.realized_pnl_cents == 3000
        assert t._cash_cents == 103_000
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0

    def test_record_mtm_preserves_invariant(self):
        """ADR-013 A2: record_mtm books daily variation margin into cash +
        realized in lockstep, preserving the accounting invariant."""
        t = PnLTracker(initial_equity_cents=1_000_000)
        t.record_mtm(12000)  # +$120 daily variation
        t.record_mtm(-4500)  # -$45 next session
        assert t.realized_pnl_cents == 7500
        assert t._cash_cents == 1_007_500
        ok, residual = t.check_accounting_consistency()
        assert ok and residual == 0

    def test_invariant_survives_checkpoint_roundtrip(self, tmp_path):
        t = PnLTracker(initial_equity_cents=100_000)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10, fee_cents=20)
        path = tmp_path / "ckpt.json"
        t.save_checkpoint(path)
        restored = PnLTracker.from_checkpoint(path)
        ok, residual = restored.check_accounting_consistency()
        assert ok and residual == 0
        assert restored._cumulative_fees_cents == 20


class TestPaperStateResidual:
    """Pure disk-state version of the invariant (used by `sibyl paper reconcile`)."""

    def test_balanced_open_position(self):
        from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

        # initial 100000, bought 10@60 → cash 99400, one open lot basis 600.
        state = {
            "initial_equity_cents": 100_000,
            "cash_cents": 99_400,
            "realized_pnl_cents": 0,
            "positions": {"KXNFL-KC": {"fills_fifo": [[60, 10]]}},
        }
        assert paper_state_residual_cents(state) == 0

    def test_detects_imbalance(self):
        from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

        state = {
            "initial_equity_cents": 100_000,
            "cash_cents": 100_400,  # +1000 cash with no realized booking
            "realized_pnl_cents": 0,
            "positions": {"KXNFL-KC": {"fills_fifo": [[60, 10]]}},
        }
        assert paper_state_residual_cents(state) == 1_000

    def test_flat_book_balanced(self):
        from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

        state = {
            "initial_equity_cents": 100_000,
            "cash_cents": 100_400,
            "realized_pnl_cents": 400,  # closed at +400, flat
            "positions": {},
        }
        assert paper_state_residual_cents(state) == 0

    def test_uncheckable_schema_returns_none(self):
        from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

        # Alpaca equities snapshot: positions have no fills_fifo.
        state = {
            "initial_equity_cents": 2_500_000,
            "cash_cents": 100_000,
            "realized_pnl_cents": 0,
            "positions": {"AAPL": {"quantity": 10, "avg_entry_price": "180"}},
        }
        assert paper_state_residual_cents(state) is None

    def test_missing_fields_returns_none(self):
        from sibyl.monitoring.pnl_tracker import paper_state_residual_cents

        assert paper_state_residual_cents({}) is None
        assert paper_state_residual_cents({"cash_cents": 1}) is None

    def test_multiple_fills(self):
        """FIFO: buy 5@60 then 5@65, close 10 via NO@25 (YES=75) — oldest first."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 5)
        tracker.record_fill("KXNFL-KC", Side.YES, 65, 5)
        tracker.record_fill("KXNFL-KC", Side.NO, 25, 10)  # NO@25 → YES=75
        # FIFO: 5@(75-60) + 5@(75-65) = 75 + 50 = 125
        assert tracker.realized_pnl_cents == 125
        assert tracker.trade_count == 2  # Two FIFO lots matched

    def test_independent_contracts(self):
        """Fills on different contracts don't interact."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        tracker.record_fill("KXNFL-BUF", Side.YES, 40, 5)
        # KC and BUF are tracked independently
        assert tracker._positions["KXNFL-KC"].quantity == 10
        assert tracker._positions["KXNFL-BUF"].quantity == 5


# ============================================================
# Position updates (unrealized P&L)
# ============================================================


class TestPositionUpdate:
    def test_unrealized_pnl(self):
        """Unrealized P&L reflects current market prices."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        positions = [
            Position(contract_id="KXNFL-KC", side=Side.YES, quantity=10, avg_entry_cents=60)
        ]
        tracker.update_positions(positions, {"KXNFL-KC": 70})
        assert tracker.unrealized_pnl_cents == 100  # (70-60)*10

    def test_unrealized_pnl_no_position(self):
        """NO position unrealized P&L uses (100 - YES_price) as current NO price."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        positions = [Position(contract_id="KC", side=Side.NO, quantity=10, avg_entry_cents=40)]
        tracker.update_positions(positions, {"KC": 30})  # YES=30 → NO=70
        assert tracker.unrealized_pnl_cents == 300  # ((100-30)-40)*10

    def test_total_equity_includes_unrealized(self):
        """total_equity = initial + realized + unrealized."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)  # Cash: 99400
        positions = [
            Position(contract_id="KXNFL-KC", side=Side.YES, quantity=10, avg_entry_cents=60)
        ]
        tracker.update_positions(positions, {"KXNFL-KC": 70})
        # initial(100000) + realized(0) + unrealized(100) = 100100
        assert tracker.total_equity_cents == 100_100

    def test_equity_flat_after_buy(self):
        """Buying contracts doesn't change equity (cost offsets position value)."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        # No unrealized update yet — equity stays at initial
        assert tracker.total_equity_cents == 100_000

    def test_equity_after_multiple_buys(self):
        """Multiple buys without unrealized update: equity stays at initial."""
        tracker = PnLTracker(initial_equity_cents=1_000_000)
        tracker.record_fill("BTC", Side.NO, 45, 500)  # 22500¢
        tracker.record_fill("ETH", Side.NO, 64, 468)  # 29952¢
        assert tracker.total_equity_cents == 1_000_000


# ============================================================
# open_positions snapshot (for Reconciler refresh — P1-C)
# ============================================================


class TestOpenPositionsSnapshot:
    """The Reconciler reads ``tracker.open_positions`` every cycle to compare
    against broker truth. Without this property yielding the actual positions
    the trader holds, every reconciliation reports N "Missing position"
    critical discrepancies and 3+ rounds trip the kill switch.
    Regression for P1-C (2026-05-15)."""

    def test_returns_empty_when_no_positions(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        assert tracker.open_positions == []

    def test_yields_one_position_after_buy(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        out = tracker.open_positions
        assert len(out) == 1
        p = out[0]
        assert p.contract_id == "KXNFL-KC"
        assert p.side == Side.YES
        assert p.quantity == 10
        assert p.avg_entry_cents == 60

    def test_volume_weighted_avg_entry_for_two_buys(self):
        """Two buys at different prices → VWAP-style avg entry."""
        tracker = PnLTracker(initial_equity_cents=1_000_000)
        tracker.record_fill("BTC", Side.YES, 50, 100)  # 5000¢ basis
        tracker.record_fill("BTC", Side.YES, 70, 100)  # 7000¢ basis → 12000/200 = 60
        out = tracker.open_positions
        assert len(out) == 1
        assert out[0].quantity == 200
        assert out[0].avg_entry_cents == 60

    def test_closed_position_excluded(self):
        """Fully-closed positions don't appear (quantity goes to 0)."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("KC", Side.NO, 30, 10)  # closes the long
        assert tracker.open_positions == []

    def test_multiple_contracts_all_yielded(self):
        tracker = PnLTracker(initial_equity_cents=1_000_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("LAR", Side.NO, 45, 20)
        tracker.record_fill("DET", Side.YES, 55, 30)
        out = tracker.open_positions
        cids = sorted(p.contract_id for p in out)
        assert cids == ["DET", "KC", "LAR"]

    def test_returned_positions_have_correct_dataclass_fields(self):
        """Reconciler._check_positions reads ``contract_id``, ``side``,
        ``quantity`` — those must be addressable + correctly typed."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("X", Side.NO, 42, 5)
        p = tracker.open_positions[0]
        # These attribute accesses are exactly what Reconciler does
        assert isinstance(p.contract_id, str) and p.contract_id == "X"
        assert isinstance(p.side, Side) and p.side == Side.NO
        assert isinstance(p.quantity, int) and p.quantity == 5


# ============================================================
# Internal unrealized P&L (update_unrealized_from_market)
# ============================================================


class TestUnrealizedFromMarket:
    def test_yes_position_profit(self):
        """YES position gains when market price rises above entry."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.update_unrealized_from_market({"KC": 70})
        assert tracker.unrealized_pnl_cents == 100  # (70-60)*10
        # Equity = initial + realized(0) + unrealized(100)
        assert tracker.total_equity_cents == 100_100

    def test_yes_position_loss(self):
        """YES position loses when market price drops below entry."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.update_unrealized_from_market({"KC": 50})
        assert tracker.unrealized_pnl_cents == -100  # (50-60)*10
        assert tracker.total_equity_cents == 99_900

    def test_no_position_profit(self):
        """NO position gains when YES price drops (NO price rises)."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.NO, 40, 10)
        tracker.update_unrealized_from_market({"KC": 30})  # YES drops → NO rises
        assert tracker.unrealized_pnl_cents == 300  # ((100-30)-40)*10

    def test_no_position_loss(self):
        """NO position loses when YES price rises above entry-implied level."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.NO, 40, 10)
        tracker.update_unrealized_from_market({"KC": 70})  # YES rises → NO drops
        assert tracker.unrealized_pnl_cents == -100  # ((100-70)-40)*10

    def test_multiple_positions(self):
        """Multiple positions aggregate correctly."""
        tracker = PnLTracker(initial_equity_cents=1_000_000)
        tracker.record_fill("BTC", Side.NO, 45, 500)
        tracker.record_fill("ETH", Side.NO, 64, 468)
        # BTC YES drops to 40 → NO=60, profit: ((100-40)-45)*500 = 7500
        # ETH YES rises to 70 → NO=30, loss: ((100-70)-64)*468 = -15912
        tracker.update_unrealized_from_market({"BTC": 40, "ETH": 70})
        assert tracker.unrealized_pnl_cents == 7500 + (-15912)
        assert tracker.total_equity_cents == 1_000_000 + 7500 - 15912

    def test_at_entry_price_zero_pnl(self):
        """YES position valued at entry price has zero unrealized P&L."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 55, 20)
        tracker.update_unrealized_from_market({"KC": 55})
        assert tracker.unrealized_pnl_cents == 0
        assert tracker.total_equity_cents == 100_000

    def test_no_position_at_entry_zero_pnl(self):
        """NO position at entry-equivalent YES price has zero unrealized P&L."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.NO, 40, 10)
        # Entry NO=40 → implied YES=60 → mark at YES=60 → NO still 40 → zero
        tracker.update_unrealized_from_market({"KC": 60})
        assert tracker.unrealized_pnl_cents == 0
        assert tracker.total_equity_cents == 100_000

    def test_fifo_multiple_lots(self):
        """Multiple FIFO lots at different prices aggregate correctly."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 50, 5)
        tracker.record_fill("KC", Side.YES, 60, 5)
        tracker.update_unrealized_from_market({"KC": 65})
        # Lot 1: (65-50)*5 = 75, Lot 2: (65-60)*5 = 25
        assert tracker.unrealized_pnl_cents == 100

    def test_missing_price_skipped(self):
        """Position with no market price is excluded from unrealized."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("BUF", Side.YES, 40, 5)
        tracker.update_unrealized_from_market({"KC": 70})
        # Only KC has price → unrealized from KC only
        assert tracker.unrealized_pnl_cents == 100  # (70-60)*10


# ============================================================
# Settlement
# ============================================================


class TestSettlement:
    def test_yes_outcome_yes_position(self):
        """YES outcome: pnl = (100 - entry) × qty."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_settlement("KXNFL-KC", outcome_yes=True, quantity=10, avg_entry_cents=60)
        assert tracker.realized_pnl_cents == 400  # (100-60)*10

    def test_no_outcome_yes_position(self):
        """NO outcome: pnl = -entry × qty (total loss)."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_settlement("KXNFL-KC", outcome_yes=False, quantity=10, avg_entry_cents=60)
        assert tracker.realized_pnl_cents == -600  # -60*10


# ============================================================
# Daily tracking
# ============================================================


class TestDailyTracking:
    def test_daily_pnl(self):
        """daily_pnl_cents tracks change since day start."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        # Buy first (reduces cash), then settle
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)  # Cash: 99400
        tracker.record_settlement("KXNFL-KC", outcome_yes=True, quantity=10, avg_entry_cents=60)
        # Settlement adds back 60*10 + (100-60)*10 = 600 + 400 = 1000
        # Cash: 99400 + 1000 = 100400, daily_pnl = 100400 - 100000 = 400
        assert tracker.daily_pnl_cents == 400

    def test_new_trading_day_resets(self):
        """new_trading_day() resets daily_pnl_cents to 0."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KXNFL-KC", Side.YES, 60, 10)
        tracker.record_settlement("KXNFL-KC", outcome_yes=True, quantity=10, avg_entry_cents=60)
        assert tracker.daily_pnl_cents == 400
        tracker.new_trading_day()
        assert tracker.daily_pnl_cents == 0


# ============================================================
# Win rate
# ============================================================


class TestWinRate:
    def test_no_trades(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        assert tracker.win_rate == 0.0

    def test_all_winners(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("A", Side.YES, 50, 5)
        tracker.record_fill("A", Side.NO, 40, 5)  # exit=60, pnl=(60-50)*5=+50
        tracker.record_fill("B", Side.YES, 40, 5)
        tracker.record_fill("B", Side.NO, 25, 5)  # exit=75, pnl=(75-40)*5=+175
        assert tracker.win_rate == 1.0

    def test_mixed(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("A", Side.YES, 50, 5)
        tracker.record_fill("A", Side.NO, 60, 5)  # exit=40, loss (40<50)
        tracker.record_fill("B", Side.YES, 40, 5)
        tracker.record_fill("B", Side.NO, 30, 5)  # exit=70, win (70>40)
        assert tracker.win_rate == pytest.approx(0.5)


# ============================================================
# Summary
# ============================================================


class TestSummary:
    def test_all_keys(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        s = tracker.summary()
        expected_keys = {
            "total_equity_cents",
            "cash_cents",
            "realized_pnl_cents",
            "unrealized_pnl_cents",
            "daily_pnl_cents",
            "trade_count",
            "winning_trades",
            "win_rate",
            "open_positions",
        }
        assert set(s.keys()) == expected_keys


# ============================================================
# Checkpointing
# ============================================================


class TestCheckpointing:
    def test_round_trip(self, tmp_path):
        """Save and load should preserve all mutable state."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("BUF", Side.NO, 40, 5)
        # Partially close KC to generate realized P&L
        tracker.record_fill("KC", Side.NO, 70, 5)

        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        assert restored._initial_equity_cents == tracker._initial_equity_cents
        assert restored._cash_cents == tracker._cash_cents
        assert restored._realized_pnl_cents == tracker._realized_pnl_cents
        assert restored._unrealized_pnl_cents == tracker._unrealized_pnl_cents
        assert restored._day_start_equity_cents == tracker._day_start_equity_cents
        assert restored._trade_count == tracker._trade_count
        assert restored._winning_trades == tracker._winning_trades
        assert restored.total_equity_cents == tracker.total_equity_cents

    def test_positions_preserved(self, tmp_path):
        """Open positions should survive round-trip."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("BUF", Side.NO, 40, 5)

        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        assert "KC" in restored._positions
        assert restored._positions["KC"].side == Side.YES
        assert restored._positions["KC"].quantity == 10
        assert "BUF" in restored._positions
        assert restored._positions["BUF"].side == Side.NO
        assert restored._positions["BUF"].quantity == 5

    def test_fifo_order_preserved(self, tmp_path):
        """FIFO deque order must survive serialization."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 50, 5)
        tracker.record_fill("KC", Side.YES, 60, 5)
        tracker.record_fill("KC", Side.YES, 70, 5)

        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        fifo = list(restored._positions["KC"].fills_fifo)
        assert fifo == [(50, 5), (60, 5), (70, 5)]

    def test_missing_file_raises(self, tmp_path):
        """from_checkpoint with missing file should raise FileNotFoundError."""
        with pytest.raises(FileNotFoundError):
            PnLTracker.from_checkpoint(tmp_path / "nonexistent.json")

    def test_closed_positions_excluded(self, tmp_path):
        """Fully closed positions (qty=0) should not appear in checkpoint."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("KC", Side.NO, 70, 10)  # Fully closed

        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        # KC is closed — should not be in restored positions
        assert "KC" not in restored._positions or restored._positions["KC"].quantity == 0

    def test_unrealized_recomputable(self, tmp_path):
        """After restore, update_unrealized_from_market should work correctly."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)

        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        restored.update_unrealized_from_market({"KC": 75})
        assert restored.unrealized_pnl_cents == 150  # (75-60)*10

    def test_creates_parent_dirs(self, tmp_path):
        """save_checkpoint should create parent directories if needed."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        path = tmp_path / "nested" / "dir" / "state.json"
        tracker.save_checkpoint(path)
        assert path.exists()

    def test_side_enum_serialization(self, tmp_path):
        """Side enum should survive JSON round-trip."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("A", Side.YES, 50, 5)
        tracker.record_fill("B", Side.NO, 40, 5)

        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)

        restored = PnLTracker.from_checkpoint(path)
        assert restored._positions["A"].side == Side.YES
        assert restored._positions["B"].side == Side.NO


# ============================================================
# Crash recovery: auxiliary state in checkpoint
# ============================================================


class TestCrashRecoveryCheckpoint:
    """PnL checkpoint piggy-backs KillSwitch + DrawdownMonitor state."""

    def test_kill_switch_state_round_trip(self, tmp_path):
        """KillSwitch state should survive checkpoint save/load."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        ks_state = {
            "triggered": True,
            "peak_equity_cents": 105_000,
            "current_equity_cents": 85_000,
            "day_start_equity_cents": 95_000,
            "current_day": "2026-02-20",
            "consecutive_errors": 3,
        }
        path = tmp_path / "state.json"
        tracker.save_checkpoint(path, kill_switch_state=ks_state)

        restored = PnLTracker.from_checkpoint(path)
        aux = restored.auxiliary_state
        assert aux["kill_switch"] == ks_state
        assert aux["drawdown"] is None

    def test_drawdown_state_round_trip(self, tmp_path):
        """DrawdownMonitor state should survive checkpoint save/load."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        dd_state = {
            "peak_equity_cents": 110_000,
            "current_equity_cents": 95_000,
            "max_drawdown_pct": 0.136,
            "last_day_equity": 98_000,
        }
        path = tmp_path / "state.json"
        tracker.save_checkpoint(path, drawdown_state=dd_state)

        restored = PnLTracker.from_checkpoint(path)
        aux = restored.auxiliary_state
        assert aux["drawdown"] == dd_state
        assert aux["kill_switch"] is None

    def test_both_auxiliary_states(self, tmp_path):
        """Both auxiliary states can coexist in one checkpoint."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        ks_state = {"triggered": False, "peak_equity_cents": 100_000}
        dd_state = {"peak_equity_cents": 100_000, "max_drawdown_pct": 0.0}
        path = tmp_path / "state.json"
        tracker.save_checkpoint(
            path,
            kill_switch_state=ks_state,
            drawdown_state=dd_state,
        )

        restored = PnLTracker.from_checkpoint(path)
        assert restored.auxiliary_state["kill_switch"] == ks_state
        assert restored.auxiliary_state["drawdown"] == dd_state

    def test_legacy_checkpoint_no_auxiliary(self, tmp_path):
        """Old checkpoints without auxiliary state should load cleanly."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        path = tmp_path / "state.json"
        tracker.save_checkpoint(path)  # No auxiliary state

        restored = PnLTracker.from_checkpoint(path)
        aux = restored.auxiliary_state
        assert aux["kill_switch"] is None
        assert aux["drawdown"] is None

    def test_auxiliary_state_fresh_tracker(self):
        """Fresh tracker (not from checkpoint) should return None auxiliary."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        aux = tracker.auxiliary_state
        assert aux["kill_switch"] is None
        assert aux["drawdown"] is None

    def test_pnl_state_unaffected_by_auxiliary(self, tmp_path):
        """Adding auxiliary state should not alter PnL fields."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)

        path = tmp_path / "state.json"
        ks_state = {"triggered": True, "peak_equity_cents": 105_000}
        tracker.save_checkpoint(path, kill_switch_state=ks_state)

        restored = PnLTracker.from_checkpoint(path)
        assert restored._cash_cents == tracker._cash_cents
        assert restored._realized_pnl_cents == tracker._realized_pnl_cents
        assert "KC" in restored._positions


# ============================================================
# Position queries
# ============================================================


class TestOpenPositionIds:
    def test_empty_tracker(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        assert tracker.open_position_ids == set()

    def test_open_positions(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("A", Side.YES, 50, 5)
        tracker.record_fill("B", Side.NO, 40, 5)
        assert tracker.open_position_ids == {"A", "B"}

    def test_closed_excluded(self):
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("A", Side.YES, 50, 5)
        tracker.record_fill("A", Side.NO, 60, 5)  # Close A
        tracker.record_fill("B", Side.NO, 40, 5)
        assert tracker.open_position_ids == {"B"}


# ============================================================
# Contract settlement (settle_contract)
# ============================================================


class TestSettleContract:
    def test_yes_position_market_yes(self):
        """YES position wins when market resolves YES."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 40, 10)
        pnl = tracker.settle_contract("KC", market_outcome_yes=True)
        # pnl = (100 - 40) * 10 = 600
        assert pnl == 600
        assert tracker.realized_pnl_cents == 600
        assert "KC" not in tracker._positions

    def test_yes_position_market_no(self):
        """YES position loses when market resolves NO."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 40, 10)
        pnl = tracker.settle_contract("KC", market_outcome_yes=False)
        # pnl = -40 * 10 = -400
        assert pnl == -400
        assert tracker.realized_pnl_cents == -400

    def test_no_position_market_no(self):
        """NO position wins when market resolves NO."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.NO, 60, 10)
        pnl = tracker.settle_contract("KC", market_outcome_yes=False)
        # NO position favorable → (100 - 60) * 10 = 400
        assert pnl == 400

    def test_no_position_market_yes(self):
        """NO position loses when market resolves YES."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.NO, 60, 10)
        pnl = tracker.settle_contract("KC", market_outcome_yes=True)
        # NO position unfavorable → -60 * 10 = -600
        assert pnl == -600

    def test_fifo_weighted_average(self):
        """Multiple FIFO fills use weighted average entry for settlement."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 40, 5)
        tracker.record_fill("KC", Side.YES, 60, 5)
        # Weighted avg = (40*5 + 60*5) / 10 = 50
        pnl = tracker.settle_contract("KC", market_outcome_yes=True)
        # pnl = (100 - 50) * 10 = 500
        assert pnl == 500

    def test_no_position_returns_none(self):
        """Settling a non-existent position returns None."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        assert tracker.settle_contract("NOPE", market_outcome_yes=True) is None

    def test_removes_from_open_positions(self):
        """Settled contract is removed from open_position_ids."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 40, 10)
        tracker.record_fill("BUF", Side.NO, 50, 5)
        tracker.settle_contract("KC", market_outcome_yes=True)
        assert tracker.open_position_ids == {"BUF"}

    def test_cash_restored_on_win(self):
        """Winning settlement restores cash (entry cost + profit)."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 40, 10)  # cash: 100000 - 400 = 99600
        tracker.settle_contract("KC", market_outcome_yes=True)
        # Settlement: cash += 40*10 + (100-40)*10 = 400 + 600 = 1000
        # Final cash: 99600 + 1000 = 100600
        assert tracker._cash_cents == 100_600


# ============================================================
# Position flip tracking
# ============================================================


class TestPositionFlips:
    def test_no_flip_on_normal_close(self):
        """Closing a position without exceeding qty produces no flip."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("KC", Side.NO, 30, 10)  # exact close
        assert tracker.position_flips == []

    def test_no_flip_on_partial_close(self):
        """Partial close does not flip."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("KC", Side.NO, 30, 5)  # partial
        assert tracker.position_flips == []

    def test_flip_recorded(self):
        """Closing more than the open qty triggers a flip event."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 5)
        tracker.record_fill("KC", Side.NO, 40, 8)  # close 5, flip 3 to NO
        assert len(tracker.position_flips) == 1
        flip = tracker.position_flips[0]
        assert flip["contract_id"] == "KC"
        assert flip["side"] == "no"
        assert flip["expected_qty"] == 5
        assert flip["actual_qty"] == 8
        assert "timestamp" in flip

    def test_flip_new_position_state(self):
        """After a flip, position is on the new side with residual qty."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 5)
        tracker.record_fill("KC", Side.NO, 40, 8)  # flip to NO with 3
        pos = tracker._positions["KC"]
        assert pos.side == Side.NO
        assert pos.quantity == 3

    def test_multiple_flips_accumulate(self):
        """Multiple flips on different contracts accumulate."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        # Flip 1: KC
        tracker.record_fill("KC", Side.YES, 60, 5)
        tracker.record_fill("KC", Side.NO, 40, 8)
        # Flip 2: BUF
        tracker.record_fill("BUF", Side.NO, 30, 3)
        tracker.record_fill("BUF", Side.YES, 70, 7)
        assert len(tracker.position_flips) == 2
        assert tracker.position_flips[0]["contract_id"] == "KC"
        assert tracker.position_flips[1]["contract_id"] == "BUF"

    def test_starts_empty(self):
        """Fresh tracker has no flips."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        assert tracker.position_flips == []

    def test_opening_fill_no_flip(self):
        """Opening a fresh position never produces a flip."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        assert tracker.position_flips == []

    def test_add_to_position_no_flip(self):
        """Adding to an existing same-side position never flips."""
        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("KC", Side.YES, 60, 10)
        tracker.record_fill("KC", Side.YES, 55, 5)
        assert tracker.position_flips == []


class TestAdoptPosition:
    """Audit 2026-05-21 AU-FOLLOWUP-2: adopt_position takes broker truth
    into local state without touching cash."""

    def test_adopt_adds_new_position(self):
        from sibyl.markets.base import Position

        tracker = PnLTracker(initial_equity_cents=100_000)
        cash_before = tracker._cash_cents

        tracker.adopt_position(
            Position(contract_id="C-1", side=Side.YES, quantity=10, avg_entry_cents=55)
        )

        opens = tracker.open_positions
        assert len(opens) == 1
        assert opens[0].contract_id == "C-1"
        assert opens[0].side == Side.YES
        assert opens[0].quantity == 10
        assert opens[0].avg_entry_cents == 55
        # Cash NOT touched (broker already debited)
        assert tracker._cash_cents == cash_before

    def test_adopt_replaces_existing_position(self):
        """Broker-as-source-of-truth: adoption replaces existing state."""
        from sibyl.markets.base import Position

        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.record_fill("C-1", Side.YES, 60, 5)

        tracker.adopt_position(
            Position(contract_id="C-1", side=Side.YES, quantity=12, avg_entry_cents=58)
        )

        opens = tracker.open_positions
        assert len(opens) == 1
        assert opens[0].quantity == 12
        assert opens[0].avg_entry_cents == 58

    def test_adopt_zero_quantity_is_noop(self):
        from sibyl.markets.base import Position

        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.adopt_position(
            Position(contract_id="C-1", side=Side.YES, quantity=0, avg_entry_cents=50)
        )
        assert tracker.open_positions == []

    def test_adopt_missing_avg_entry_safe(self):
        """avg_entry_cents=0 is still a valid synthetic basis."""
        from sibyl.markets.base import Position

        tracker = PnLTracker(initial_equity_cents=100_000)
        tracker.adopt_position(
            Position(contract_id="C-1", side=Side.YES, quantity=5, avg_entry_cents=0)
        )
        opens = tracker.open_positions
        assert len(opens) == 1
        assert opens[0].avg_entry_cents == 0

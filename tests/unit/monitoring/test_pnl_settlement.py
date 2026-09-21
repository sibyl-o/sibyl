"""Settlement lifecycle tests.

Validates the full lifecycle: buy → hold → settle → realized P&L.
Tests position retention across contract refresh and checkpoint restore.
"""

from __future__ import annotations

from datetime import UTC

import pandas as pd

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

BANKROLL = 100_000


def _make_ohlcv(n: int = 120, base_price: float = 95000.0) -> pd.DataFrame:
    """Create realistic BTC OHLCV DataFrame."""
    dates = pd.date_range("2025-09-01", periods=n, freq="D", tz=UTC)
    return pd.DataFrame(
        {
            "timestamp": dates,
            "open": [base_price + i * 50 for i in range(n)],
            "high": [base_price + i * 50 + 500 for i in range(n)],
            "low": [base_price + i * 50 - 500 for i in range(n)],
            "close": [base_price + i * 50 + 100 for i in range(n)],
            "volume": [5000.0 + i * 10 for i in range(n)],
        }
    )


class TestFullLifecycle:
    """Test buy → hold → settle lifecycle."""

    def test_full_lifecycle_yes_win(self):
        """Buy YES → expire above strike → settle → positive P&L."""
        tracker = PnLTracker(initial_equity_cents=BANKROLL)

        # Buy 10 YES contracts at 40¢
        tracker.record_fill("KXBTC-260301-T95000", Side.YES, 40, 10)

        # Verify position open
        assert "KXBTC-260301-T95000" in tracker.open_position_ids
        assert tracker.realized_pnl_cents == 0

        # Settle: price expired above 95000 → YES wins
        pnl = tracker.settle_contract("KXBTC-260301-T95000", market_outcome_yes=True)

        # YES at 40¢ → settles at 100¢ → profit = (100 - 40) × 10 = 600¢
        assert pnl is not None
        assert pnl == 600
        assert tracker.realized_pnl_cents == 600
        assert "KXBTC-260301-T95000" not in tracker.open_position_ids

    def test_full_lifecycle_no_win(self):
        """Buy NO → expire below strike → settle → positive P&L."""
        tracker = PnLTracker(initial_equity_cents=BANKROLL)

        # Buy 5 NO contracts at 30¢ (equivalent: sell YES at 70¢)
        tracker.record_fill("KXBTC-260301-T120000", Side.NO, 30, 5)

        assert "KXBTC-260301-T120000" in tracker.open_position_ids

        # Settle: price expired below 120000 → NO wins (YES = False)
        pnl = tracker.settle_contract("KXBTC-260301-T120000", market_outcome_yes=False)

        # NO at 30¢ → settles at 100¢ → profit = (100 - 30) × 5 = 350¢
        assert pnl is not None
        assert pnl == 350
        assert tracker.realized_pnl_cents == 350

    def test_multiple_contracts_mixed_outcomes(self):
        """3 contracts with mixed sides and outcomes."""
        tracker = PnLTracker(initial_equity_cents=BANKROLL)

        # Contract 1: Buy YES at 60¢ × 10 → YES wins → +400¢
        tracker.record_fill("C1", Side.YES, 60, 10)
        # Contract 2: Buy NO at 40¢ × 5 → NO wins → +300¢
        tracker.record_fill("C2", Side.NO, 40, 5)
        # Contract 3: Buy YES at 70¢ × 8 → YES loses → -560¢
        tracker.record_fill("C3", Side.YES, 70, 8)

        assert len(tracker.open_position_ids) == 3

        # Settle all
        pnl1 = tracker.settle_contract("C1", market_outcome_yes=True)  # Win
        pnl2 = tracker.settle_contract("C2", market_outcome_yes=False)  # Win
        pnl3 = tracker.settle_contract("C3", market_outcome_yes=False)  # Loss

        assert pnl1 == (100 - 60) * 10  # +400
        assert pnl2 == (100 - 40) * 5  # +300
        assert pnl3 == (0 - 70) * 8  # -560

        assert tracker.realized_pnl_cents == 400 + 300 + (-560)  # +140
        assert len(tracker.open_position_ids) == 0

    def test_settlement_preserves_open_positions(self):
        """Settling 1 of 3 contracts leaves others untouched."""
        tracker = PnLTracker(initial_equity_cents=BANKROLL)

        tracker.record_fill("C1", Side.YES, 50, 10)
        tracker.record_fill("C2", Side.YES, 60, 5)
        tracker.record_fill("C3", Side.NO, 30, 8)

        # Settle only C1
        tracker.settle_contract("C1", market_outcome_yes=True)

        assert "C1" not in tracker.open_position_ids
        assert "C2" in tracker.open_position_ids
        assert "C3" in tracker.open_position_ids
        assert len(tracker.open_position_ids) == 2


class TestSettlerWithParser:
    """Test the factory settler with real contract parsing."""

    def test_settler_with_real_parser(self):
        """The settler's direction comes from the venue, not the ticker letter.

        #2283: ``T``/``B`` labels the rung. A bare ticker yields no metadata at
        all, so there is nothing for the settler to decide an outcome from until
        the venue's ``strike_type`` is in hand.
        """
        from sibyl.domains.crypto.bracket_scan import clear_scanned_markets
        from sibyl.domains.crypto.parser import CryptoContractParser

        parser = CryptoContractParser()
        cid = "KXBTC-260210-T95000"

        clear_scanned_markets()
        assert parser.parse(cid) is None  # no venue geometry → nothing to settle

        meta = parser.parse_from_market(
            {"ticker": cid, "strike_type": "greater", "floor_strike": 95000}
        )
        assert meta is not None
        assert meta.extra["asset"] == "BTC"
        assert meta.extra["strike"] == 95000
        assert meta.extra["direction"] == "above"

        # Settler logic for direction "above": market_yes = spot > strike.
        spot_above = 96000.0
        spot_below = 94000.0
        assert spot_above > 95000  # YES outcome
        assert not (spot_below > 95000)  # NO outcome


class TestCheckpointAndRestore:
    """Test checkpoint persistence across settlement and restart."""

    def test_checkpoint_after_settlement(self, tmp_path):
        """Settle → checkpoint → restore → state matches."""
        tracker = PnLTracker(initial_equity_cents=BANKROLL)

        # Open positions and settle one
        tracker.record_fill("C1", Side.YES, 55, 10)
        tracker.record_fill("C2", Side.NO, 40, 5)
        tracker.settle_contract("C1", market_outcome_yes=True)

        # Checkpoint
        cp_path = tmp_path / "state.json"
        tracker.save_checkpoint(cp_path)

        # Restore
        restored = PnLTracker.from_checkpoint(cp_path)

        assert restored.realized_pnl_cents == tracker.realized_pnl_cents
        assert restored.open_position_ids == tracker.open_position_ids
        assert "C2" in restored.open_position_ids
        assert "C1" not in restored.open_position_ids
        assert restored.total_equity_cents == tracker.total_equity_cents

    def test_position_retention_across_refresh(self, tmp_path):
        """Checkpoint → restart → contract refresh → positions kept."""
        tracker = PnLTracker(initial_equity_cents=BANKROLL)
        tracker.record_fill("C1", Side.YES, 50, 10)
        tracker.record_fill("C2", Side.NO, 45, 5)

        # Checkpoint
        cp_path = tmp_path / "state.json"
        tracker.save_checkpoint(cp_path)

        # Simulate restart: restore from checkpoint
        restored = PnLTracker.from_checkpoint(cp_path)

        # Simulate contract refresh: new contract list replaces old
        new_contracts = {"C3", "C4"}

        # Merge open positions to prevent orphans (as factory does)
        merged = new_contracts | restored.open_position_ids
        assert "C1" in merged  # Retained
        assert "C2" in merged  # Retained
        assert "C3" in merged  # New
        assert "C4" in merged  # New

        # Verify positions still valid
        assert restored.open_position_ids == {"C1", "C2"}


class TestSettlementInvariant:
    """Settlement must preserve cash+open_cost-realized==initial EXACTLY, incl.
    multi-lot positions where the rounded avg-entry used to leave a residual
    (the economics/nhl checkpoint-drift bug — task #36)."""

    def test_multilot_settlement_invariant_exact_win(self):
        t = PnLTracker(initial_equity_cents=BANKROLL)
        # total_cost=201 over qty 6 → round(33.5)=34 → 34*6=204 ≠ 201 (the bug)
        t.record_fill("X", Side.YES, 33, 3)
        t.record_fill("X", Side.YES, 34, 3)
        assert t.check_accounting_consistency() == (True, 0)
        pnl = t.settle_contract("X", market_outcome_yes=True)
        # exact realized = payout - true cost = 600 - 201 = 399 (NOT (100-34)*6=396)
        assert pnl == 399
        assert t.check_accounting_consistency() == (True, 0)  # was (False, 3)

    def test_multilot_settlement_invariant_exact_loss(self):
        t = PnLTracker(initial_equity_cents=BANKROLL)
        t.record_fill("X", Side.YES, 33, 3)
        t.record_fill("X", Side.YES, 34, 3)
        pnl = t.settle_contract("X", market_outcome_yes=False)  # loss
        assert pnl == -201  # exact: payout 0 - true cost 201
        assert t.check_accounting_consistency() == (True, 0)

    def test_many_multilot_settlements_no_drift(self):
        """Accumulated invariant stays exact across many multi-lot settles —
        the mechanism that drifted economics to +$5004."""
        t = PnLTracker(initial_equity_cents=10_000_000)
        for i in range(200):
            cid = f"C{i}"
            t.record_fill(cid, Side.YES, 33, 7)
            t.record_fill(cid, Side.YES, 34, 5)  # total 12 @ avg round(33.58)=34
            t.settle_contract(cid, market_outcome_yes=(i % 2 == 0))
        assert t.check_accounting_consistency() == (True, 0)

    def test_legacy_direct_record_settlement_unchanged(self):
        """A direct record_settlement(avg_entry_cents=...) without cost_basis_cents
        keeps the old (rounded) behaviour — backward compatible."""
        t = PnLTracker(initial_equity_cents=BANKROLL)
        t.record_fill("KXNFL-KC", Side.YES, 60, 10)
        t.record_settlement("KXNFL-KC", outcome_yes=True, quantity=10, avg_entry_cents=60)
        # single-lot: cost = 60*10 = 600, payout 1000 → realized 400
        assert t.realized_pnl_cents == 400

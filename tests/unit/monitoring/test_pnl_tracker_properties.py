"""Property-based tests for pnl_tracker financial invariants.

These tests catch entire classes of bugs by asserting invariants that must
hold over a randomized input space. Examples of bugs they would catch:

- FC-1/FC-2 (equity BUY/SELL using 100-price): violates the equity roundtrip
  invariant — a BUY@X followed by SELL@X should produce exactly 0 PnL, but
  with the bug it produced (X - (100-X)) * qty = garbage.
- record_fill duplication: two identical fills shouldn't double-count.
- YES/NO settlement: total payoff must equal 100c × winning_side_qty.

Run only these tests with:
  uv run pytest tests/unit/monitoring/test_pnl_tracker_properties.py -q
"""

from __future__ import annotations

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from sibyl.markets.base import Side
from sibyl.monitoring.pnl_tracker import PnLTracker

# ─────────────────────────────────────────────────────────────
# Hypothesis strategies tuned to the domain
# ─────────────────────────────────────────────────────────────

# Prediction-market prices live in [1, 99] cents
pm_prices = st.integers(min_value=1, max_value=99)

# Equity prices in cents (1¢ to $10,000)
equity_prices = st.integers(min_value=1, max_value=1_000_000)

# Order quantities (positive, bounded to avoid integer overflow in assertions)
qtys = st.integers(min_value=1, max_value=1000)

# Contract IDs — arbitrary strings that don't collide
contract_ids = st.text(min_size=3, max_size=20, alphabet=st.characters(
    whitelist_categories=("Lu", "Ll", "Nd"), whitelist_characters="-_"))


# ─────────────────────────────────────────────────────────────
# Invariant 1: equity BUY→SELL roundtrip PnL = (sell - buy) × qty
# ─────────────────────────────────────────────────────────────

class TestEquityRoundtrip:
    """Regression guard for FC-1/FC-2: equity positions must use direct price,
    not 100-price complement."""

    @given(
        buy_price=equity_prices,
        sell_price=equity_prices,
        qty=qtys,
    )
    @settings(max_examples=50, deadline=None)
    def test_buy_then_sell_pnl_is_spread(self, buy_price, sell_price, qty):
        cid = "TEST-EQUITY-BUY"
        tracker = PnLTracker(initial_equity_cents=100_000_000)  # $1M starting cash
        tracker.record_fill(cid, Side.BUY, buy_price, qty)
        realized_before = tracker.realized_pnl_cents
        tracker.record_fill(cid, Side.SELL, sell_price, qty)
        expected_pnl = (sell_price - buy_price) * qty
        actual_pnl = tracker.realized_pnl_cents - realized_before
        assert actual_pnl == expected_pnl, (
            f"BUY@{buy_price} → SELL@{sell_price} × {qty}: "
            f"expected PnL {expected_pnl}c, got {actual_pnl}c"
        )

    @given(buy_price=equity_prices, qty=qtys)
    @settings(max_examples=30, deadline=None)
    def test_buy_then_sell_at_same_price_is_zero_pnl(self, buy_price, qty):
        cid = "TEST-EQUITY-FLAT"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.BUY, buy_price, qty)
        realized_before = tracker.realized_pnl_cents
        tracker.record_fill(cid, Side.SELL, buy_price, qty)
        assert tracker.realized_pnl_cents - realized_before == 0


# ─────────────────────────────────────────────────────────────
# Invariant 2: prediction-market YES hedged with NO = 100c at settlement
# ─────────────────────────────────────────────────────────────

class TestPredictionMarketComplement:
    """For prediction markets, YES + NO always sums to 100c. Buying YES then
    closing by buying NO at matching price gives the formula (100 - NO_price) - YES_entry."""

    @given(
        yes_entry=pm_prices,
        no_exit=pm_prices,
        qty=qtys,
    )
    @settings(max_examples=50, deadline=None)
    def test_yes_entry_no_exit_uses_complement(self, yes_entry, no_exit, qty):
        cid = "TEST-PM"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.YES, yes_entry, qty)
        realized_before = tracker.realized_pnl_cents
        # Exiting YES by buying NO: the NO fill closes the YES position,
        # and the exit-price for YES = 100 - NO_price
        tracker.record_fill(cid, Side.NO, no_exit, qty)
        expected_exit_price = 100 - no_exit
        expected_pnl = (expected_exit_price - yes_entry) * qty
        actual_pnl = tracker.realized_pnl_cents - realized_before
        assert actual_pnl == expected_pnl


# ─────────────────────────────────────────────────────────────
# Invariant 3: record_fill is not idempotent, but two separate fills always add
# ─────────────────────────────────────────────────────────────

class TestFillAdditivity:
    """Fills compose: record_fill(qty=a) + record_fill(qty=b) = record_fill(qty=a+b)
    in terms of resulting position quantity."""

    @given(price=equity_prices, qty_a=qtys, qty_b=qtys)
    @settings(max_examples=30, deadline=None)
    def test_two_buys_accumulate_quantity(self, price, qty_a, qty_b):
        cid = "TEST-ADD"
        tracker = PnLTracker(initial_equity_cents=1_000_000_000)
        tracker.record_fill(cid, Side.BUY, price, qty_a)
        tracker.record_fill(cid, Side.BUY, price, qty_b)
        pos = tracker._positions.get(cid)
        assert pos is not None
        assert pos.quantity == qty_a + qty_b


# ─────────────────────────────────────────────────────────────
# Invariant 4: unrealized PnL for equity uses direct price, not complement
# ─────────────────────────────────────────────────────────────

class TestEquityMarkToMarket:
    """Regression guard for pnl_tracker.py:251 bug (the sibling of FC-1/FC-2).
    update_unrealized_from_market must produce the same formula as record_fill
    would for a close at the given price."""

    @given(buy_price=equity_prices, mark=equity_prices, qty=qtys)
    @settings(max_examples=30, deadline=None)
    def test_equity_buy_mtm_uses_direct_price(self, buy_price, mark, qty):
        cid = "TEST-MTM-BUY"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.BUY, buy_price, qty)
        tracker.update_unrealized_from_market({cid: mark})
        expected_unrealized = (mark - buy_price) * qty
        assert tracker.unrealized_pnl_cents == expected_unrealized, (
            f"BUY@{buy_price}, mark={mark} × {qty}: "
            f"expected {expected_unrealized}c unrealized, got {tracker.unrealized_pnl_cents}c"
        )

    @given(sell_price=equity_prices, mark=equity_prices, qty=qtys)
    @settings(max_examples=30, deadline=None)
    def test_equity_sell_mtm_reverses_sign(self, sell_price, mark, qty):
        """Short position: mark going DOWN is profit (entry - mark)."""
        cid = "TEST-MTM-SELL"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.SELL, sell_price, qty)
        tracker.update_unrealized_from_market({cid: mark})
        expected_unrealized = (sell_price - mark) * qty
        assert tracker.unrealized_pnl_cents == expected_unrealized


# ─────────────────────────────────────────────────────────────
# Invariant 5: settlement conservation — payoff total matches winning side
# ─────────────────────────────────────────────────────────────

class TestSettlementConservation:
    """When a prediction-market contract settles, the total payoff across
    all holders must equal 100c × (winning side quantity)."""

    @given(entry_price=pm_prices, qty=qtys)
    @settings(max_examples=30, deadline=None)
    def test_yes_winner_pays_100_minus_entry(self, entry_price, qty):
        cid = "TEST-SETTLE-YES-WIN"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.YES, entry_price, qty)
        realized_before = tracker.realized_pnl_cents
        tracker.record_settlement(cid, outcome_yes=True,
                                   quantity=qty, avg_entry_cents=entry_price)
        expected_pnl = (100 - entry_price) * qty
        assert tracker.realized_pnl_cents - realized_before == expected_pnl

    @given(entry_price=pm_prices, qty=qtys)
    @settings(max_examples=30, deadline=None)
    def test_yes_loser_loses_entry(self, entry_price, qty):
        cid = "TEST-SETTLE-YES-LOSE"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.YES, entry_price, qty)
        realized_before = tracker.realized_pnl_cents
        tracker.record_settlement(cid, outcome_yes=False,
                                   quantity=qty, avg_entry_cents=entry_price)
        expected_pnl = -entry_price * qty
        assert tracker.realized_pnl_cents - realized_before == expected_pnl

    @given(entry_price=equity_prices, qty=qtys)
    @settings(max_examples=20, deadline=None)
    def test_settlement_rejects_equity_position(self, entry_price, qty):
        """Defense-in-depth: record_settlement must NOT process equity positions."""
        cid = "TEST-SETTLE-EQUITY"
        tracker = PnLTracker(initial_equity_cents=100_000_000)
        tracker.record_fill(cid, Side.BUY, entry_price, qty)
        realized_before = tracker.realized_pnl_cents
        # Attempt invalid settlement on equity — should be a no-op
        tracker.record_settlement(cid, outcome_yes=True,
                                   quantity=qty, avg_entry_cents=entry_price)
        # No PnL should have been recorded
        assert tracker.realized_pnl_cents == realized_before


# ─────────────────────────────────────────────────────────────
# Invariant 6: partial fills compose into whole
# ─────────────────────────────────────────────────────────────

class TestPartialFillComposition:
    """Breaking a trade into N smaller fills at the same price must produce
    identical PnL to one big fill."""

    @given(
        price=equity_prices,
        split=st.lists(qtys, min_size=2, max_size=5),
        exit_price=equity_prices,
    )
    @settings(max_examples=20, deadline=None)
    def test_partial_fills_equal_bulk_fill(self, price, split, exit_price):
        total_qty = sum(split)
        assume(total_qty < 10000)  # avoid overflow

        # Scenario A: one big BUY
        cid_a = "TEST-BULK-A"
        a = PnLTracker(initial_equity_cents=100_000_000)
        a.record_fill(cid_a, Side.BUY, price, total_qty)
        a_realized_before = a.realized_pnl_cents
        a.record_fill(cid_a, Side.SELL, exit_price, total_qty)
        a_pnl = a.realized_pnl_cents - a_realized_before

        # Scenario B: split into N BUYs at same price
        cid_b = "TEST-BULK-B"
        b = PnLTracker(initial_equity_cents=100_000_000)
        for q in split:
            b.record_fill(cid_b, Side.BUY, price, q)
        b_realized_before = b.realized_pnl_cents
        b.record_fill(cid_b, Side.SELL, exit_price, total_qty)
        b_pnl = b.realized_pnl_cents - b_realized_before

        assert a_pnl == b_pnl, (
            f"Bulk vs split PnL mismatch: bulk={a_pnl}, split={b_pnl}, "
            f"split sizes={split}, price={price}, exit={exit_price}"
        )

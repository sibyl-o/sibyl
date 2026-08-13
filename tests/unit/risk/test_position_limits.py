"""Tests for position limit checker — Layers 1-3 of risk hierarchy."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.markets.base import Position, Side
from sibyl.risk.position_limits import LimitConfig, PositionLimitChecker
from sibyl.trading.signal import Signal


def _signal(
    contract_id: str = "TEST-01",
    side: Side = Side.YES,
    quantity: int = 10,
    price_cents: int = 50,
    edge_cents: int = 5,
) -> Signal:
    """Helper to build test signals."""
    return Signal(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        price_cents=price_cents,
        edge_cents=edge_cents,
        model_prob=0.55,
        confidence=0.8,
        strategy="test",
    )


def _position(
    contract_id: str = "TEST-01",
    side: Side = Side.YES,
    quantity: int = 10,
    avg_entry_cents: int = 50,
) -> Position:
    """Helper to build test positions."""
    return Position(
        contract_id=contract_id,
        side=side,
        quantity=quantity,
        avg_entry_cents=avg_entry_cents,
    )


# ============================================================
# Layer 1: Single position size
# ============================================================


class TestSinglePositionLimit:
    """Layer 1 — max 5% of bankroll per position."""

    def test_small_signal_approved(self):
        """Signal well within limit passes cleanly."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        sig = _signal(quantity=5, price_cents=50)  # 250¢ = 0.25%
        result = checker.check(sig, [])
        assert result.approved
        assert not result.reduced

    def test_exact_limit_approved(self):
        """Signal exactly at the 5% limit passes."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        # 5% of 100,000 = 5,000¢. At 50¢/contract → 100 contracts
        sig = _signal(quantity=100, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved

    def test_over_limit_reduced(self):
        """Signal exceeding limit gets quantity reduced."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        # 5% = 5,000¢. At 50¢/contract → max 100. Ask for 200.
        sig = _signal(quantity=200, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved
        assert result.reduced
        assert sig.quantity <= 100

    def test_existing_position_counted(self):
        """Existing position is counted toward the limit."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        existing = _position(quantity=90, avg_entry_cents=50)  # 4,500¢ used
        sig = _signal(quantity=50, price_cents=50)  # Wants 2,500¢ more → total 7,000 > 5,000
        result = checker.check(sig, [existing])
        assert result.approved
        assert result.reduced
        assert sig.quantity <= 10  # Only room for 10 more contracts

    def test_fully_blocked_when_maxed_out(self):
        """Signal blocked when existing position already at limit."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        existing = _position(quantity=100, avg_entry_cents=50)  # Already at 5,000¢
        sig = _signal(quantity=10, price_cents=50)
        result = checker.check(sig, [existing])
        assert not result.approved
        assert result.layer == "position_size"


# ============================================================
# Layer 2: Total exposure
# ============================================================


class TestTotalExposure:
    """Layer 2 — max 25% total exposure across all positions."""

    def test_no_positions_approved(self):
        """Signal with no existing positions passes easily."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        sig = _signal(quantity=10, price_cents=50)  # 500¢ = 0.5%
        result = checker.check(sig, [])
        assert result.approved

    def test_exposure_near_limit_reduced(self):
        """Signal reduced when total exposure would exceed limit."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        # Current: 24% exposure (24,000¢)
        positions = [_position(f"POS-{i}", quantity=24, avg_entry_cents=100) for i in range(10)]
        # 10 × 24 × 100 = 24,000¢. Max = 25,000¢. Room for 1,000¢.
        sig = _signal(quantity=30, price_cents=50)  # Wants 1,500¢
        result = checker.check(sig, positions)
        assert result.approved
        assert result.reduced
        # Should be reduced to fit within remaining 1,000¢
        assert sig.quantity <= 20  # 20 × 50 = 1,000¢

    def test_exposure_limit_blocks(self):
        """Signal blocked when exposure is already at limit."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        # Already at 25% (25,000¢)
        positions = [_position(f"POS-{i}", quantity=50, avg_entry_cents=50) for i in range(10)]
        sig = _signal(quantity=10, price_cents=50)
        result = checker.check(sig, positions)
        assert not result.approved
        assert result.layer == "total_exposure"


# ============================================================
# Layer 3: Correlation group
# ============================================================


class TestCorrelationGroup:
    """Layer 3 — max 10% in correlated contract group."""

    def test_no_group_skips_check(self):
        """Contract not in any group skips correlation check."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC", "KC-SPREAD": "KC"},
        )
        sig = _signal(contract_id="BUF-WIN", quantity=10, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved

    def test_group_within_limit(self):
        """Contract in group but within 10% limit passes."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC", "KC-SPREAD": "KC"},
        )
        sig = _signal(contract_id="KC-WIN", quantity=10, price_cents=50)  # 500¢ = 0.5%
        result = checker.check(sig, [])
        assert result.approved

    def test_group_over_limit_blocked(self):
        """Signal blocked when correlated group at limit."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC", "KC-SPREAD": "KC"},
        )
        # Existing KC position: 10,000¢ = 10% (at limit)
        existing = _position("KC-SPREAD", quantity=200, avg_entry_cents=50)
        sig = _signal(contract_id="KC-WIN", quantity=10, price_cents=50)
        result = checker.check(sig, [existing])
        assert not result.approved
        assert result.layer == "correlation"

    def test_risk_reducing_exit_not_blocked_at_group_cap(self):
        """The trip-#2300 fix (rescued 2026-08-13 from the killswitch
        investigator's stranded prod edit): an order on the OPPOSITE side of an
        existing same-contract position is an exit — it reduces projected net
        exposure and must never be blocked as fresh exposure. Blocking the
        exit of a losing position turns a drawdown into a kill-switch trip."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC", "KC-SPREAD": "KC"},
        )
        # Group at its 10% cap entirely on KC-WIN YES.
        existing = _position("KC-WIN", side=Side.YES, quantity=200, avg_entry_cents=50)
        exit_sig = _signal(contract_id="KC-WIN", side=Side.NO, quantity=100, price_cents=50)
        result = checker.check(exit_sig, [existing])
        assert result.approved, result.reason

    def test_same_side_add_still_blocked_at_group_cap(self):
        """The projected-netting fix must not weaken the cap for same-side
        adds: piling MORE onto the capped side still blocks at the
        correlation layer. Group cap is split across two contracts so the
        per-position layer cannot fire first and mask this check."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC", "KC-SPREAD": "KC"},
        )
        existing = [
            _position("KC-SPREAD", side=Side.YES, quantity=150, avg_entry_cents=50),  # 7500¢
            _position("KC-WIN", side=Side.YES, quantity=50, avg_entry_cents=50),  # 2500¢
        ]
        add_sig = _signal(contract_id="KC-WIN", side=Side.YES, quantity=10, price_cents=50)
        result = checker.check(add_sig, existing)
        assert not result.approved
        assert result.layer == "correlation"

    def test_oversized_cheap_flip_cannot_fabricate_headroom(self):
        """Panel of #1794 (the live defect this rewrite replaces): under
        cost-basis netting, YES 50@99 + a prospective NO 500@10 'netted' to
        |4950−5000| = 50¢ — while the true worst-case loss (YES settles: only
        50 of the 500 NO contracts are matched) is 4,950¢. Matched-quantity
        accounting must price the unmatched remainder in full and block at a
        cap the fabricated 50¢ would have sailed under."""
        checker = PositionLimitChecker(
            bankroll_cents=40_000,  # 10% cap = 4000¢ < the true 4950¢
            correlation_groups={"KC-WIN": "KC"},
        )
        existing = [_position("KC-WIN", side=Side.YES, quantity=50, avg_entry_cents=99)]
        flip = _signal(contract_id="KC-WIN", side=Side.NO, quantity=500, price_cents=10)
        # The arithmetic pin: the projected model must report the TRUE
        # worst-case loss (4950¢ = 9950 total cost − 100¢×50 matched pairs),
        # not the cost-basis fabrication (|4950−5000| = 50¢).
        assert checker._projected_net_exposure(existing, flip) == 4950
        # And end-to-end the full 500-lot must never be approved as-is —
        # whichever layer intervenes, the surviving quantity's projected
        # exposure must sit within the 4000¢ group cap.
        result = checker.check(flip, existing)
        if result.approved:
            assert result.signal.quantity < 500
            surviving = _signal(
                contract_id="KC-WIN",
                side=Side.NO,
                quantity=result.signal.quantity,
                price_cents=10,
            )
            assert checker._projected_net_exposure(existing, surviving) <= 4_000

    def test_exit_below_entry_prices_only_the_locked_loss(self):
        """Kimi's case: hold YES 100@70, exit via NO 100@40 — cost-basis
        netting left |7000−4000| = 3000¢ of phantom exposure and could block
        the exit of a collapsed position. Matched-quantity accounting prices
        the fully-matched book at its locked loss (1000¢) only."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,  # cap 10000¢
            correlation_groups={"KC-WIN": "KC", "KC-SPREAD": "KC"},
        )
        existing = [
            _position("KC-WIN", side=Side.YES, quantity=100, avg_entry_cents=70),  # 7000¢
            _position("KC-SPREAD", side=Side.YES, quantity=55, avg_entry_cents=50),  # 2750¢
        ]
        # Group sits at 9750¢ of 10000¢; the exit's 4000¢ under cost-basis
        # phantom math would blow the cap — matched math takes the KC-WIN
        # book to its 1000¢ locked loss and the exit clears.
        exit_sig = _signal(contract_id="KC-WIN", side=Side.NO, quantity=100, price_cents=40)
        result = checker.check(exit_sig, existing)
        assert result.approved, result.reason

    def test_matched_churn_does_not_grow_exposure(self):
        """Alternating 'exits' must not smuggle exposure: fully matched pairs
        bought at a combined 100¢ carry zero worst-case loss, so churning
        YES/NO pairs leaves projected exposure flat."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC"},
        )
        churn = []
        for _ in range(5):
            churn.append(_position("KC-WIN", side=Side.YES, quantity=10, avg_entry_cents=50))
            churn.append(_position("KC-WIN", side=Side.NO, quantity=10, avg_entry_cents=50))
        assert checker._projected_net_exposure(churn, None) == 0
        sig = _signal(contract_id="KC-WIN", side=Side.YES, quantity=10, price_cents=50)
        assert checker.check(sig, churn).approved

    def test_over_cap_book_partial_exit_approved(self):
        """Panel round 2 (Kimi CRITICAAL-class): with the book ALREADY over
        cap, the old headroom//price clip returned 0 and blocked every
        partial risk-reducing exit — reproducing trip #2300. A risk-non-
        increasing order must always pass."""
        checker = PositionLimitChecker(
            bankroll_cents=40_000,  # 10% cap = 4000¢; book below sits at 4950¢
            correlation_groups={"KC-WIN": "KC"},
        )
        existing = [_position("KC-WIN", side=Side.YES, quantity=50, avg_entry_cents=99)]
        partial_exit = _signal(contract_id="KC-WIN", side=Side.NO, quantity=20, price_cents=10)
        # Projection falls 4950 → 4950+200−2000 = 3150: strictly risk-reducing.
        assert checker._projected_net_exposure(existing, partial_exit) == 3150
        result = checker.check(partial_exit, existing)
        assert result.approved, result.reason

    def test_layer2_total_exposure_uses_matched_netting(self):
        """Panel round 2 (Kimi CRITICAL): the cost-basis fabrication survived
        at Layer 2. The oversized-flip book must project its true worst-case
        loss through _net_exposure/_check_total_exposure as well."""
        checker = PositionLimitChecker(bankroll_cents=40_000)
        existing = [_position("KC-WIN", side=Side.YES, quantity=50, avg_entry_cents=99)]
        # Old cost-basis: |4950 − 5000| = 50. Matched: 4950.
        assert (
            checker._net_exposure(
                existing + [_position("KC-WIN", side=Side.NO, quantity=500, avg_entry_cents=10)]
            )
            == 4950
        )

    def test_clip_inverts_the_projection(self):
        """The clip must solve projection(q) ≤ limit, not divide headroom by
        price: same-side add over cap clips to the exact boundary quantity."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,  # cap 10000¢
            correlation_groups={"KC-WIN": "KC"},
        )
        existing = [_position("KC-WIN", side=Side.YES, quantity=150, avg_entry_cents=50)]  # 7500¢
        add = _signal(contract_id="KC-WIN", side=Side.YES, quantity=100, price_cents=50)
        qty = checker._clip_quantity_to_projection(existing, add, limit=10_000)
        assert qty == 50  # 7500 + 50×50 = 10000 exactly; 51 would breach

    def test_non_binary_sides_never_net(self):
        """Fail-closed for equities-style sides: BUY/SELL are order actions,
        not contract sides — they must add gross, never net against anything
        (the panel's _SIDE_MAP finding: mapping sell→no let an equities exit
        inflate or deflate a binary book it has nothing to do with)."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"AAPL": "TECH"},
        )
        existing = [_position("AAPL", side=Side.BUY, quantity=100, avg_entry_cents=50)]  # 5000¢
        sell = _signal(contract_id="AAPL", side=Side.SELL, quantity=100, price_cents=60)  # 6000¢
        # Gross accounting: 5000 + 6000 = 11000¢ — nothing nets. The old
        # _SIDE_MAP would have read this as |5000−6000| = 1000¢.
        assert checker._projected_net_exposure(existing, sell) == 11_000


# ============================================================
# Cash reserve (Layer 4 in position_limits)
# ============================================================


class TestCashReserve:
    """Cash reserve — maintain 50% minimum cash."""

    def test_plenty_of_cash(self):
        """Signal approved when plenty of cash available."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        sig = _signal(quantity=10, price_cents=50)  # 500¢
        result = checker.check(sig, [])
        assert result.approved

    def test_cash_reserve_blocks(self):
        """Signal blocked when it would violate cash reserve."""
        config = LimitConfig(
            min_bankroll_reserve_pct=0.50,
            max_position_pct=1.0,  # Disable position limit
            max_exposure_pct=1.0,  # Disable exposure limit
            max_correlation_pct=1.0,  # Disable correlation limit
        )
        checker = PositionLimitChecker(bankroll_cents=100_000, config=config)
        # Reserve = 50,000¢. Available = 100,000 - 50,000 = 50,000¢.
        # Already 49,500¢ in positions → only 500¢ available.
        positions = [_position(f"P-{i}", quantity=99, avg_entry_cents=50) for i in range(10)]
        # 10 × 99 × 50 = 49,500¢ exposure
        sig = _signal(quantity=20, price_cents=50)  # Wants 1,000¢ but only 500 available
        result = checker.check(sig, positions)
        # Should be reduced or blocked
        assert result.approved is True and result.reduced or not result.approved
        if not result.approved:
            assert result.layer == "cash_reserve"


# ============================================================
# Integration
# ============================================================


class TestLimitCheckIntegration:
    """Multi-layer integration tests."""

    def test_bankroll_update(self):
        """update_bankroll changes all limit calculations."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        checker.update_bankroll(200_000)
        # 5% of 200,000 = 10,000. At 50¢ → 200 contracts
        sig = _signal(quantity=200, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved
        assert not result.reduced

    def test_custom_config(self):
        """Custom config overrides defaults."""
        config = LimitConfig(
            max_position_pct=0.02,  # Tighter: 2%
            max_exposure_pct=0.10,  # Tighter: 10%
        )
        checker = PositionLimitChecker(bankroll_cents=100_000, config=config)
        # 2% of 100,000 = 2,000. At 50¢ → max 40 contracts
        sig = _signal(quantity=50, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved
        assert result.reduced
        assert sig.quantity <= 40

    def test_result_properties(self):
        """LimitCheckResult tracks modifications correctly."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        sig = _signal(quantity=200, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved
        assert result.reduced
        assert result.was_modified
        assert result.original_quantity == 200
        assert sig.quantity < 200


# ============================================================
# Net exposure (B8 fix — opposing positions cancel)
# ============================================================


class TestNetExposure:
    """Opposing YES/NO positions on same contract net out."""

    def test_fully_hedged_zero_exposure(self):
        """YES + NO on same contract = zero net exposure."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("C-1", side=Side.YES, quantity=50, avg_entry_cents=60),
            _position("C-1", side=Side.NO, quantity=50, avg_entry_cents=40),
        ]
        # Matched-quantity worst-case loss (panel of #1794): 50 matched pairs
        # bought at a combined 100¢/pair settle at exactly their cost — the
        # book is truly riskless, and the title of this test finally holds
        # (the old cost-basis |3000−2000| = 1000¢ contradicted it).
        assert checker._net_exposure(positions) == 0

    def test_same_side_adds_up(self):
        """Multiple YES positions on same contract sum normally."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("C-1", side=Side.YES, quantity=30, avg_entry_cents=50),
            _position("C-1", side=Side.YES, quantity=20, avg_entry_cents=60),
        ]
        # YES total = 30*50 + 20*60 = 1500 + 1200 = 2700¢, NO = 0
        # Net = |2700 - 0| = 2700¢
        assert checker._net_exposure(positions) == 2700

    def test_different_contracts_sum(self):
        """Positions in different contracts always add."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("C-1", side=Side.YES, quantity=50, avg_entry_cents=60),
            _position("C-2", side=Side.YES, quantity=50, avg_entry_cents=40),
        ]
        # C-1: |3000 - 0| = 3000, C-2: |2000 - 0| = 2000
        assert checker._net_exposure(positions) == 5000

    def test_partial_hedge(self):
        """Partial hedge reduces but doesn't eliminate exposure."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("C-1", side=Side.YES, quantity=100, avg_entry_cents=60),
            _position("C-1", side=Side.NO, quantity=30, avg_entry_cents=40),
        ]
        # Matched-quantity worst-case loss: total cost 7200¢ − 100¢×30 matched
        # pairs = 4200¢ (settle-NO loses 7200−3000=4200; settle-YES loses
        # 7200−10000 < 0 → profit). The old cost-basis |6000−1200| = 4800¢
        # over-counted the hedge's residual risk by 600¢.
        assert checker._net_exposure(positions) == 4200

    def test_hedged_book_doesnt_block_new_signal(self):
        """Balanced book should NOT trigger exposure limits."""
        config = LimitConfig(
            max_position_pct=1.0,  # Disable position limit
            max_exposure_pct=0.10,  # Tight 10% exposure limit
            max_correlation_pct=1.0,
            min_bankroll_reserve_pct=0.0,
        )
        checker = PositionLimitChecker(bankroll_cents=100_000, config=config)
        # Nearly balanced book: YES cost=5000, NO cost=4500 → net=500
        positions = [
            _position("C-1", side=Side.YES, quantity=100, avg_entry_cents=50),
            _position("C-1", side=Side.NO, quantity=90, avg_entry_cents=50),
        ]
        # Net exposure = |5000 - 4500| = 500¢ (0.5% of bankroll)
        # Max = 10% = 10,000¢. Plenty of room.
        sig = _signal(contract_id="C-2", quantity=50, price_cents=50)  # 2500¢
        result = checker.check(sig, positions)
        assert result.approved

    def test_empty_positions_zero_exposure(self):
        """No positions = zero exposure."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        assert checker._net_exposure([]) == 0

    def test_buy_position_counted_as_long(self):
        """BUY side maps to long (yes) exposure."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("AAPL", side=Side.BUY, quantity=100, avg_entry_cents=50),
        ]
        # BUY → yes, cost = 100*50 = 5000¢
        assert checker._net_exposure(positions) == 5000

    def test_sell_position_counted_as_short(self):
        """SELL side maps to short (no) exposure."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("AAPL", side=Side.SELL, quantity=100, avg_entry_cents=50),
        ]
        # SELL → no, cost = 100*50 = 5000¢
        assert checker._net_exposure(positions) == 5000

    def test_buy_sell_positions_add_gross(self):
        """BUY/SELL are order ACTIONS, not binary contract sides — they never
        net (panel of #1794: the old sell→no mapping let an equities exit
        deflate — or inflate — a netting model that only makes sense for
        yes/no settlement). Gross, fail-closed."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("AAPL", side=Side.BUY, quantity=100, avg_entry_cents=60),
            _position("AAPL", side=Side.SELL, quantity=50, avg_entry_cents=40),
        ]
        assert checker._net_exposure(positions) == 8000

    def test_mixed_yes_buy_on_different_contracts(self):
        """YES and BUY positions on different contracts both count."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        positions = [
            _position("PRED-01", side=Side.YES, quantity=50, avg_entry_cents=60),
            _position("AAPL", side=Side.BUY, quantity=50, avg_entry_cents=40),
        ]
        # PRED-01: |3000 - 0| = 3000, AAPL: |2000 - 0| = 2000
        assert checker._net_exposure(positions) == 5000


# ============================================================
# Dynamic group resolver (risk audit fix)
# ============================================================


class TestGroupResolver:
    """Dynamic correlation group resolution via group_resolver callable."""

    def test_resolver_fallback_when_static_misses(self):
        """Resolver is called when static dict has no entry."""

        def resolver(contract_id: str) -> str | None:
            if "BTC" in contract_id:
                return "BTC"
            return None

        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            group_resolver=resolver,
        )
        group = checker._resolve_group("KXBTC-26FEB-ABOVE-90000")
        assert group == "BTC"

    def test_static_dict_takes_precedence(self):
        """Static dict entry is preferred over resolver."""

        def resolver(contract_id: str) -> str | None:
            return "DYNAMIC"

        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC"},
            group_resolver=resolver,
        )
        assert checker._resolve_group("KC-WIN") == "KC"

    def test_resolver_returns_none_skips_check(self):
        """When resolver returns None, correlation check is skipped."""

        def resolver(contract_id: str) -> str | None:
            return None

        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            group_resolver=resolver,
        )
        sig = _signal(contract_id="UNKNOWN-01", quantity=10, price_cents=50)
        result = checker.check(sig, [])
        assert result.approved

    def test_resolver_blocks_over_correlation_limit(self):
        """Dynamic resolver enables correlation limit enforcement."""

        def resolver(contract_id: str) -> str | None:
            if "BTC" in contract_id:
                return "BTC"
            return None

        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            group_resolver=resolver,
        )
        # Existing BTC position: 200 × 50¢ = 10,000¢ = 10% (at limit)
        existing = _position("KXBTC-SPREAD-01", quantity=200, avg_entry_cents=50)
        sig = _signal(contract_id="KXBTC-ABOVE-90000", quantity=10, price_cents=50)
        result = checker.check(sig, [existing])
        assert not result.approved
        assert result.layer == "correlation"

    def test_existing_positions_resolved_dynamically(self):
        """Resolver is used for existing position group lookup too."""

        def resolver(contract_id: str) -> str | None:
            if "BTC" in contract_id:
                return "BTC"
            if "ETH" in contract_id:
                return "ETH"
            return None

        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            group_resolver=resolver,
        )
        # ETH position should NOT count toward BTC group
        existing = _position("KXETH-ABOVE-3000", quantity=200, avg_entry_cents=50)
        sig = _signal(contract_id="KXBTC-ABOVE-90000", quantity=10, price_cents=50)
        result = checker.check(sig, [existing])
        assert result.approved

    def test_no_resolver_uses_static_dict_only(self):
        """Backward compat: without resolver, only static dict is consulted."""
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            correlation_groups={"KC-WIN": "KC"},
        )
        # Known contract: uses static dict
        assert checker._resolve_group("KC-WIN") == "KC"
        # Unknown contract: returns None (no resolver)
        assert checker._resolve_group("UNKNOWN-01") is None

    def test_max_correlation_pct_from_config(self):
        """Custom max_correlation_pct flows through to LimitConfig."""
        config = LimitConfig(max_correlation_pct=0.05)
        assert config.max_correlation_pct == 0.05

        def resolver(cid: str) -> str | None:
            return "BTC" if "BTC" in cid else None

        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            config=config,
            group_resolver=resolver,
        )
        # 5% of 100,000 = 5,000¢. At 50¢/contract → max 100 contracts.
        # Existing: 90 × 50 = 4,500¢. Room for 10 more (500¢).
        existing = _position("KXBTC-A", quantity=90, avg_entry_cents=50)
        sig = _signal(contract_id="KXBTC-B", quantity=50, price_cents=50)
        result = checker.check(sig, [existing])
        assert result.approved
        assert result.reduced
        assert sig.quantity <= 10


# ============================================================
# Audit R-RISK-1 — sibyl_events publishing on rejection
# ============================================================


class TestRiskBreachPublishing:
    """When a layer rejects a signal, PositionLimitChecker must call
    event_bus.publish_risk_breach (when injected). Mirrors the KillSwitch
    pattern from PR #71. Caller-provided MagicMock keeps the test free of
    DB / connection state."""

    def _maxed_existing(self):
        """Existing position at 5% layer-1 cap — blocks any further qty."""
        return _position(quantity=100, avg_entry_cents=50)  # 5,000¢ = 5%

    def test_no_event_bus_no_publish(self):
        """Backwards-compat: callers without an injected bus see no call.

        Prevents the ``AttributeError: NoneType has no publish_risk_breach``
        regression class that would happen if we forgot the None-guard."""
        checker = PositionLimitChecker(bankroll_cents=100_000)
        sig = _signal(quantity=10, price_cents=50)
        result = checker.check(sig, [self._maxed_existing()])
        assert not result.approved
        # No bus injected — no exception, no call recorded anywhere.

    def test_layer1_rejection_publishes(self):
        """Layer 1 rejection emits gate=position_limits, layer carrying the
        rejecting layer string, reason from result, contract_id from signal."""
        bus = MagicMock()
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            event_bus=bus,
            domain="nhl",
        )
        sig = _signal(contract_id="TEST-01", quantity=10, price_cents=50)
        result = checker.check(sig, [self._maxed_existing()])
        assert not result.approved
        bus.publish_risk_breach.assert_called_once()
        kwargs = bus.publish_risk_breach.call_args.kwargs
        assert kwargs["gate"] == "position_limits"
        assert kwargs["layer"] == result.layer
        assert kwargs["contract_id"] == "TEST-01"
        assert kwargs["domain"] == "nhl"
        assert "reason" in kwargs

    def test_event_bus_failure_does_not_crash_check(self):
        """publish_risk_breach raising must NOT propagate to the trade-decision
        path. Mirrors the KillSwitch persistence path's error discipline."""
        bus = MagicMock()
        bus.publish_risk_breach.side_effect = RuntimeError("PG down")
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            event_bus=bus,
        )
        sig = _signal(quantity=10, price_cents=50)
        # Must not raise — the rejection result must still be returned.
        result = checker.check(sig, [self._maxed_existing()])
        assert not result.approved

    def test_approved_signal_does_not_publish(self):
        """Only rejections produce events — approved signals are silent."""
        bus = MagicMock()
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            event_bus=bus,
        )
        sig = _signal(quantity=5, price_cents=50)  # 250¢ = 0.25%
        result = checker.check(sig, [])
        assert result.approved
        bus.publish_risk_breach.assert_not_called()

    def test_trace_id_propagated_from_signal_metadata(self):
        """If the signal carries a trace_id in metadata, the bus call uses it
        — closes the cross-process audit chain so an operator can grep one
        ID across kill_switch + risk_breach + settlement events."""
        bus = MagicMock()
        checker = PositionLimitChecker(
            bankroll_cents=100_000,
            event_bus=bus,
        )
        sig = _signal(quantity=10, price_cents=50)
        sig.metadata = {"trace_id": "trace_pos_lim_abc"}
        checker.check(sig, [self._maxed_existing()])
        kwargs = bus.publish_risk_breach.call_args.kwargs
        assert kwargs["trace_id"] == "trace_pos_lim_abc"


# ============================================================
# Layer 4c: Scalar-bracket leg-count concentration (crypto)
# ============================================================


class TestBracketConcentration:
    """Layer 4c — cap distinct legs held on one crypto scalar-bracket event.

    Regression guard for kill-switch trip #382: a crypto book accumulated 8
    ``no`` legs on one BTC price event (``KXBTC-26JUN0508``) that collapsed
    together and drove a 10.1% drawdown. The legs of one scalar-bracket event
    are one correlated exposure unit, not independent bets (CLAUDE.md Kalshi
    scalar-bracket rule), so the leg count per event is capped at
    ``max_same_expiry_contracts`` (default 3).
    """

    # Bankroll large enough that no other layer can bind — isolates Layer 4c.
    _BANKROLL = 10_000_000

    def _checker(self, **kw) -> PositionLimitChecker:
        return PositionLimitChecker(bankroll_cents=self._BANKROLL, **kw)

    def _legs(self, *contract_ids: str) -> list[Position]:
        return [_position(contract_id=cid, side=Side.NO) for cid in contract_ids]

    def test_fourth_leg_same_event_blocked(self):
        """A 4th NEW leg on an event already holding 3 legs is rejected."""
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        sig = _signal(contract_id="KXBTC-26JUN0508-B62350", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"
        assert "KXBTC-26JUN0508" in result.reason

    def test_third_leg_under_cap_approved(self):
        """A 3rd leg (only 2 held) is within the cap and approved."""
        held = self._legs("KXBTC-26JUN0508-B62050", "KXBTC-26JUN0508-B62150")
        sig = _signal(contract_id="KXBTC-26JUN0508-B62250", side=Side.NO)
        result = self._checker().check(sig, held)
        assert result.approved

    def test_different_event_not_blocked(self):
        """Legs on a DIFFERENT event (different hour/day) are their own unit."""
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        # Same asset, same calendar day, different hourly event → distinct bucket.
        sig = _signal(contract_id="KXBTC-26JUN0511-B60050", side=Side.NO)
        result = self._checker().check(sig, held)
        assert result.approved

    def test_tail_and_between_share_event_bucket(self):
        """A ``T`` (tail) leg counts in the same event bucket as ``B`` legs."""
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        sig = _signal(contract_id="KXBTC-26JUN0508-T54200", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"

    def test_adding_to_existing_leg_allowed(self):
        """Topping up a leg already held does not grow the correlated-leg count."""
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        sig = _signal(contract_id="KXBTC-26JUN0508-B62050", side=Side.NO)
        result = self._checker().check(sig, held)
        assert result.approved

    def test_non_crypto_multistrike_not_blocked(self):
        """Independent economics multi-PERIOD strikes must NOT be collapsed.

        ``KXGDP-26Q1/Q2/Q3`` are separate settlement events, not a partition —
        each period gets its OWN event key (866-FU-3), so one leg per release
        never approaches the per-event cap.
        """
        held = self._legs("KXGDP-26Q1", "KXGDP-26Q2", "KXGDP-26Q3")
        sig = _signal(contract_id="KXGDP-26Q4", side=Side.NO)
        result = self._checker().check(sig, held)
        assert result.approved

    def test_equities_ticker_noop(self):
        """Bare equity tickers are not crypto → no bracket bucket, no block."""
        held = self._legs("AAPL", "MSFT", "GOOGL")
        sig = _signal(contract_id="NVDA", side=Side.YES, price_cents=50)
        result = self._checker().check(sig, held)
        assert result.approved

    def test_max_same_expiry_zero_disables(self):
        """``max_same_expiry_contracts <= 0`` turns the cap off entirely."""
        cfg = LimitConfig(max_same_expiry_contracts=0)
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
            "KXBTC-26JUN0508-B62350",
        )
        sig = _signal(contract_id="KXBTC-26JUN0508-B62450", side=Side.NO)
        result = self._checker(config=cfg).check(sig, held)
        assert result.approved

    def test_custom_cap_two(self):
        """The cap honours a custom ``max_same_expiry_contracts``."""
        cfg = LimitConfig(max_same_expiry_contracts=2)
        held = self._legs("KXETH-26JUN0511-B1560", "KXETH-26JUN0511-B1580")
        sig = _signal(contract_id="KXETH-26JUN0511-B1600", side=Side.NO)
        result = self._checker(config=cfg).check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"

    def test_exit_signal_bypasses(self):
        """Genuine stop-loss / exit signals are never blocked — they reduce exposure.

        Genuine = an opposite-side position in the SAME contract is held
        (2026-07-16 hardening: the bypass verifies the claim instead of
        trusting metadata — see TestExitBypassVerification).
        """
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        held.append(_position(contract_id="KXBTC-26JUN0508-B62350", side=Side.YES))
        sig = _signal(contract_id="KXBTC-26JUN0508-B62350", side=Side.NO)
        sig.metadata = {"stop_loss": True}
        result = self._checker().check(sig, held)
        assert result.approved
        assert result.layer == "exit_bypass"

    def test_spoofed_exit_no_longer_bypasses(self):
        """An exit tag WITHOUT a held opposite-side position is an entry.

        Trusting the metadata blindly was the MLB NYMPHI flip-amplifier:
        oversized 'exits' skipped every limit layer, flipped the book, and
        grew an unchecked opposite-side position.
        """
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        sig = _signal(contract_id="KXBTC-26JUN0508-B62350", side=Side.NO)
        sig.metadata = {"stop_loss": True}
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"

    def test_breach_publishes_to_event_bus(self):
        """A bracket breach rolls up to the risk_breach event stream."""
        bus = MagicMock()
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        sig = _signal(contract_id="KXBTC-26JUN0508-B62350", side=Side.NO)
        result = self._checker(event_bus=bus, domain="crypto").check(sig, held)
        assert not result.approved
        kwargs = bus.publish_risk_breach.call_args.kwargs
        assert kwargs["layer"] == "bracket_concentration"

    def test_reproduces_trip_382_accumulation(self):
        """Feeding the trip-382 ladder leg-by-leg stops after 3 legs.

        Before this layer, all 8 ``no`` legs on ``KXBTC-26JUN0508`` were
        accepted as independent bets. Now only the first 3 enter; the rest are
        blocked while those 3 are held.
        """
        checker = self._checker()
        ladder = [f"KXBTC-26JUN0508-B62{n}50" for n in range(8)]
        held: list[Position] = []
        approved = 0
        for cid in ladder:
            result = checker.check(_signal(contract_id=cid, side=Side.NO), held)
            if result.approved:
                approved += 1
                held.append(_position(contract_id=cid, side=Side.NO))
        assert approved == 3
        assert len(held) == 3

    def test_default_cap_is_three(self):
        """The default cap the count tests above silently depend on is 3 (TC5).

        Pins ``max_same_expiry_contracts`` so a change to the default produces
        one clear failure here rather than scattered off-by-N failures across
        the count tests (and the efficacy bound below).
        """
        assert LimitConfig().max_same_expiry_contracts == 3

    def test_trip_382_collapse_stays_under_drawdown_threshold(self):
        """Efficacy regression (DE5): the surviving legs' worst-case collapse
        stays well under the crypto kill-switch drawdown gate — at the REAL
        production config, not a toy bankroll.

        The 12 count tests assert leg-count blocking; none assert the
        load-bearing property that what the ladder ALLOWS, if it all stops out,
        cannot by itself re-trip the 10% crypto drawdown gate that fired on
        trip #382. This pins that. Modeled on ``configs/paper_crypto.toml``
        (bankroll $10k; max_drawdown_pct / max_position_pct / max_correlation_pct
        = 0.10). Run WITH and WITHOUT the correlation ``group_resolver`` to show
        the COUNT cap — not Layer 3 — is the operative control at production
        sizing (the alarming "unsafe without the resolver" figures only appear
        at an unrealistic ~$1k bankroll). Resolver-independent aggregate-dollar
        bounding is now ALSO enforced directly by Layer 4c's per-event $ ceiling
        (866-FU-2, ``max_bracket_event_pct``); only the strategy-side joint-Kelly
        *sizing* (SP1) remains deferred.
        """
        BANKROLL = 1_000_000  # configs/paper_crypto.toml bankroll_cents ($10k)
        MAX_DRAWDOWN_PCT = 0.10  # configs/paper_crypto.toml max_drawdown_pct
        ENTRY, COLLAPSE_EXIT, QTY = 55, 6, 100  # the trip-382 ladder shape
        cfg = LimitConfig(max_position_pct=0.10, max_correlation_pct=0.10)
        ladder = [f"KXBTC-26JUN0508-B62{n}50" for n in range(8)]

        def _btc_group(cid: str) -> str | None:
            return "BTC" if cid.upper().startswith("KXBTC") else None

        def _run(group_resolver) -> tuple[int, int]:
            checker = PositionLimitChecker(
                bankroll_cents=BANKROLL, config=cfg, group_resolver=group_resolver
            )
            held: list[Position] = []
            approved_qty = 0
            for cid in ladder:
                sig = _signal(contract_id=cid, side=Side.NO, quantity=QTY, price_cents=ENTRY)
                result = checker.check(sig, held)
                if result.approved:
                    # check() reduces signal.quantity in place when a layer trims it.
                    approved_qty += result.signal.quantity
                    held.append(
                        _position(
                            contract_id=cid,
                            side=Side.NO,
                            quantity=result.signal.quantity,
                            avg_entry_cents=ENTRY,
                        )
                    )
            return len(held), approved_qty

        # Production wires a resolver mapping every BTC leg to one group; the
        # default checker does not. Both must keep the collapse under threshold.
        for resolver in (_btc_group, None):
            n_legs, total_qty = _run(resolver)
            assert n_legs == 3, f"count cap should admit exactly 3 legs (resolver={resolver})"
            collapse_loss = total_qty * (ENTRY - COLLAPSE_EXIT)
            assert collapse_loss < MAX_DRAWDOWN_PCT * BANKROLL, (
                f"surviving legs' collapse {collapse_loss}¢ must stay under the "
                f"{MAX_DRAWDOWN_PCT:.0%} drawdown gate "
                f"({int(MAX_DRAWDOWN_PCT * BANKROLL)}¢); resolver={resolver}"
            )

    # ------------------------------------------------------------------
    # Weather scalar-bracket ladders (FU-1). KX{HIGH,LOW,SNOW,RAIN,WIND}
    # legs settle off one (city, date, metric) print, so a deep ladder
    # collapses together — the same correlated-leg trap as crypto. The cap
    # now keys on the shared is_scalar_bracket classifier, so these are
    # capped per event, while distinct city/date/metric stay independent.
    # ------------------------------------------------------------------

    def test_weather_fourth_leg_same_event_blocked(self):
        """A 4th NY daily-high threshold leg is blocked when 3 are held."""
        held = self._legs(
            "KXHIGHNY-26JUN12-T75",
            "KXHIGHNY-26JUN12-T80",
            "KXHIGHNY-26JUN12-T85",
        )
        sig = _signal(contract_id="KXHIGHNY-26JUN12-T90", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"
        assert "WX:DAILY_HIGH:2026-06-12:NY" in result.reason

    def test_weather_uncapped_ladder_reproduced(self):
        """GB1 regression: a 20-leg one-event weather ladder caps at 3.

        Before FU-1 the crypto-only gate left this fully uncapped (20/20
        approved); now only the first 3 legs of the event enter.
        """
        checker = self._checker()
        ladder = [f"KXHIGHNY-26JUN12-T{60 + n}" for n in range(20)]
        held: list[Position] = []
        approved = 0
        for cid in ladder:
            result = checker.check(_signal(contract_id=cid, side=Side.NO), held)
            if result.approved:
                approved += 1
                held.append(_position(contract_id=cid, side=Side.NO))
        assert approved == 3
        assert len(held) == 3

    def test_weather_distinct_city_independent(self):
        """A different city's daily-high event is its own exposure unit."""
        held = self._legs(
            "KXHIGHNY-26JUN12-T75",
            "KXHIGHNY-26JUN12-T80",
            "KXHIGHNY-26JUN12-T85",
        )
        sig = _signal(contract_id="KXHIGHCHI-26JUN12-T70", side=Side.NO)
        assert self._checker().check(sig, held).approved

    def test_weather_high_and_low_independent(self):
        """Daily-high and daily-low settle off different prints → distinct events."""
        held = self._legs(
            "KXHIGHNY-26JUN12-T75",
            "KXHIGHNY-26JUN12-T80",
            "KXHIGHNY-26JUN12-T85",
        )
        sig = _signal(contract_id="KXLOWNY-26JUN12-T40", side=Side.NO)
        assert self._checker().check(sig, held).approved

    def test_weather_legacy_form_buckets_by_city(self):
        """Legacy ``KXHIGH-DATE-CITY-T`` form buckets by city, not just date."""
        held = self._legs(
            "KXHIGH-26JAN15-CHI-T30",
            "KXHIGH-26JAN15-CHI-T35",
            "KXHIGH-26JAN15-CHI-T40",
        )
        blocked = self._checker().check(
            _signal(contract_id="KXHIGH-26JAN15-CHI-T45", side=Side.NO), held
        )
        assert not blocked.approved
        assert blocked.layer == "bracket_concentration"
        # A different city on the same date is an independent event.
        other_city = self._checker().check(
            _signal(contract_id="KXHIGH-26JAN15-NYC-T45", side=Side.NO), held
        )
        assert other_city.approved

    def test_weather_snowfall_ladder_capped(self):
        """A non-temperature metric (snowfall) ladder is capped too."""
        held = self._legs(
            "KXSNOW-26JAN15-CHI-S2",
            "KXSNOW-26JAN15-CHI-S4",
            "KXSNOW-26JAN15-CHI-S6",
        )
        sig = _signal(contract_id="KXSNOW-26JAN15-CHI-S8", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"

    def test_weather_subzero_daily_low_ladder_capped(self):
        """WS1 regression: a sub-zero daily-low ladder caps at 3, not 9.

        Negative strikes (``-T-5``) must land in the SAME event bucket as the
        positive legs — before the parser-field key fix they split into separate
        ``…-T`` buckets and a 9-leg winter ladder admitted all 9 (3× the cap).
        """
        checker = self._checker()
        ladder = [f"KXLOWCHI-26JAN15-T{t}" for t in (-10, -8, -6, -4, -2, 0, 2, 4, 6)]
        held: list[Position] = []
        approved = 0
        for cid in ladder:
            result = checker.check(_signal(contract_id=cid, side=Side.NO), held)
            if result.approved:
                approved += 1
                held.append(_position(contract_id=cid, side=Side.NO))
        assert approved == 3

    def test_weather_wind_and_rain_ladders_capped(self):
        """The remaining metrics (wind, rain) are capped per event too."""
        for fam, strike in (("KXWIND", "W"), ("KXRAIN", "R")):
            held = self._legs(
                f"{fam}-26JAN15-CHI-{strike}10",
                f"{fam}-26JAN15-CHI-{strike}20",
                f"{fam}-26JAN15-CHI-{strike}30",
            )
            sig = _signal(contract_id=f"{fam}-26JAN15-CHI-{strike}40", side=Side.NO)
            result = self._checker().check(sig, held)
            assert not result.approved, f"{fam} 4th leg should be blocked"
            assert result.layer == "bracket_concentration"

    def test_weather_two_events_in_held_set_isolated(self):
        """Two distinct weather events in one book are capped independently."""
        held = self._legs(
            "KXHIGHNY-26JUN12-T75",
            "KXHIGHNY-26JUN12-T80",
            "KXHIGHNY-26JUN12-T85",
            "KXHIGHCHI-26JUN12-T70",
            "KXHIGHCHI-26JUN12-T75",
        )
        # 3rd CHI leg (only 2 held) is within cap …
        chi = self._checker().check(
            _signal(contract_id="KXHIGHCHI-26JUN12-T80", side=Side.NO), held
        )
        assert chi.approved
        # … but a 4th NY leg (3 held) is blocked — events don't pool.
        ny = self._checker().check(_signal(contract_id="KXHIGHNY-26JUN12-T90", side=Side.NO), held)
        assert not ny.approved
        assert ny.layer == "bracket_concentration"

    # ------------------------------------------------------------------
    # Economics same-release strike ladders (866-FU-3). A CPI/GDP/Fed
    # release lists many strikes of ONE print — the identical correlated-
    # leg trap as crypto/weather — but distinct *periods* are genuinely
    # independent releases (KXGDP-26JUL30 vs -26OCT29 must NOT collapse).
    # LIVE risk since economics settlement resurrected (#1380/#1381):
    # FOMC Jul-29 + Q2 GDP Jul-30 settle within two weeks.
    # ------------------------------------------------------------------

    def test_econ_gdp_fourth_leg_same_release_blocked(self):
        """A 4th strike on ONE GDP release (release-date-keyed form, #1380)
        is rejected — all strikes settle off the same BEA print."""
        held = self._legs(
            "KXGDP-26JUL30-T1.0",
            "KXGDP-26JUL30-T1.5",
            "KXGDP-26JUL30-T2.0",
        )
        sig = _signal(contract_id="KXGDP-26JUL30-T2.5", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"
        assert "ECON:GDP:2026Q2" in result.reason

    def test_econ_gdp_different_releases_independent(self):
        """A strike on a DIFFERENT release (Q3, Oct) is its own exposure unit."""
        held = self._legs(
            "KXGDP-26JUL30-T1.0",
            "KXGDP-26JUL30-T1.5",
            "KXGDP-26JUL30-T2.0",
        )
        sig = _signal(contract_id="KXGDP-26OCT29-T1.5", side=Side.NO)
        assert self._checker().check(sig, held).approved

    def test_econ_gdp_legacy_and_release_forms_pool(self):
        """Legacy quarter-keyed legs (KXGDP-26Q2-*, already in the paper book
        per configs/paper_economics.toml) and new release-date-keyed legs of
        the SAME quarter's print count into one event bucket."""
        held = self._legs(
            "KXGDP-26Q2-T1.0",
            "KXGDP-26Q2-T1.5",
            "KXGDP-26JUL30-T2.0",
        )
        sig = _signal(contract_id="KXGDP-26JUL30-T2.5", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"

    def test_econ_cpi_uncapped_ladder_reproduced(self):
        """CT1 regression: the 8-leg CPI ladder that admitted 8/8 caps at 3.

        Before 866-FU-3 the economics forms got no event key, so
        ``sibyl-paper-economics.service`` could accumulate a full same-release
        ladder through the real checker (characterized 8/8 pre-fix).
        """
        checker = self._checker()
        ladder = [f"KXCPI-26JUL-T0.{n}" for n in range(1, 9)]
        held: list[Position] = []
        approved = 0
        for cid in ladder:
            result = checker.check(_signal(contract_id=cid, side=Side.NO), held)
            if result.approved:
                approved += 1
                held.append(_position(contract_id=cid, side=Side.NO))
        assert approved == 3
        assert len(held) == 3

    def test_econ_fed_partition_groups_per_meeting(self):
        """The 5 FOMC outcomes (H0/H25/H26/C25/C26) of ONE meeting are a
        mutually-exclusive partition → capped as one event."""
        held = self._legs(
            "KXFEDDECISION-26JUL-H0",
            "KXFEDDECISION-26JUL-H25",
            "KXFEDDECISION-26JUL-C25",
        )
        blocked = self._checker().check(
            _signal(contract_id="KXFEDDECISION-26JUL-C26", side=Side.NO), held
        )
        assert not blocked.approved
        assert blocked.layer == "bracket_concentration"
        # A different meeting (Sep) is an independent event.
        other_meeting = self._checker().check(
            _signal(contract_id="KXFEDDECISION-26SEP-H0", side=Side.NO), held
        )
        assert other_meeting.approved

    def test_econ_ratecut_ladder_capped(self):
        """Cumulative rate-cut-count thresholds off one deadline are one unit."""
        held = self._legs(
            "KXRATECUTCOUNT-26DEC31-T2",
            "KXRATECUTCOUNT-26DEC31-T3",
            "KXRATECUTCOUNT-26DEC31-T4",
        )
        sig = _signal(contract_id="KXRATECUTCOUNT-26DEC31-T5", side=Side.NO)
        result = self._checker().check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"

    def test_econ_single_strike_per_release_unaffected(self):
        """One leg per release across many series/periods — nothing binds.

        Non-ladder economics usage (a single strike per independent release)
        must pass exactly as before the economics key existed.
        """
        held = self._legs(
            "KXCPI-26JUL-T0.1",
            "KXCPI-26AUG-T0.1",  # different month → different release
            "KXPAYROLLS-26JUL-T30000",  # different series, same month
            "KXGDP-26JUL30-T1.5",
        )
        sig = _signal(contract_id="KXPCE-26JUL-T2.5", side=Side.NO)
        result = self._checker().check(sig, held)
        assert result.approved
        assert not result.reduced

    def test_econ_adding_to_existing_leg_allowed(self):
        """Topping up a held economics leg does not grow the leg count."""
        held = self._legs(
            "KXGDP-26JUL30-T1.0",
            "KXGDP-26JUL30-T1.5",
            "KXGDP-26JUL30-T2.0",
        )
        sig = _signal(contract_id="KXGDP-26JUL30-T2.0", side=Side.NO)
        assert self._checker().check(sig, held).approved

    def test_econ_event_dollar_ceiling_binds(self):
        """866-FU-2's $ ceiling now also covers an economics release: the
        aggregate cost-basis across one release's strikes reduces-to-fit at
        ``max_bracket_event_pct``, resolver-independent."""
        cfg = LimitConfig(max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(
            bankroll_cents=1_000_000, config=cfg
        )  # $10k → ceiling 100_000¢
        held = [
            _position("KXGDP-26JUL30-T1.0", side=Side.NO, quantity=1600, avg_entry_cents=50)
        ]  # 80_000¢ = 8%
        # Wants 2000 @ 50¢ = 100_000¢; only 20_000¢ of room → 400 contracts.
        sig = _signal(contract_id="KXGDP-26JUL30-T1.5", side=Side.NO, quantity=2000, price_cents=50)
        result = checker.check(sig, held)
        assert result.approved
        assert result.reduced
        assert sig.quantity == 400
        # And once the release is AT the ceiling, a further new leg is blocked.
        held.append(_position("KXGDP-26JUL30-T1.5", side=Side.NO, quantity=400, avg_entry_cents=50))
        blocked = checker.check(
            _signal(contract_id="KXGDP-26JUL30-T2.0", side=Side.NO, quantity=10, price_cents=50),
            held,
        )
        assert not blocked.approved
        assert blocked.layer == "bracket_concentration"
        assert "$ exposure" in blocked.reason

    # ------------------------------------------------------------------
    # Aggregate $ ceiling (866-FU-2 / DE2). A scalar-bracket event's total
    # cost-basis is capped per event (max_bracket_event_pct), reduce-to-fit
    # like Layer 3 but RESOLVER-INDEPENDENT — so the count cap × per-position
    # cap can't compound into a large correlated bet when no group_resolver
    # is wired. Uses a $10k bankroll so the percentages are legible.
    # ------------------------------------------------------------------

    def test_default_bracket_event_pct_is_ten_percent(self):
        assert LimitConfig().max_bracket_event_pct == 0.10

    def test_event_dollar_ceiling_reduces_to_fit(self):
        """A leg that would push event $ over the ceiling is reduced, not blocked."""
        cfg = LimitConfig(max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(
            bankroll_cents=1_000_000, config=cfg
        )  # $10k → ceiling 100_000¢
        held = [
            _position("KXBTC-26JUN0508-B62050", quantity=1600, avg_entry_cents=50)
        ]  # 80_000¢ = 8%
        # Wants 2000 @ 50¢ = 100_000¢; only 20_000¢ of room → 400 contracts.
        sig = _signal(
            contract_id="KXBTC-26JUN0508-B62150", side=Side.NO, quantity=2000, price_cents=50
        )
        result = checker.check(sig, held)
        assert result.approved
        assert result.reduced
        assert sig.quantity == 400

    def test_event_dollar_ceiling_blocks_when_full(self):
        """When the event is already at the $ ceiling, a new leg is blocked."""
        cfg = LimitConfig(max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        held = [
            _position("KXBTC-26JUN0508-B62050", quantity=2000, avg_entry_cents=50)
        ]  # 100_000¢ = 10%
        sig = _signal(
            contract_id="KXBTC-26JUN0508-B62150", side=Side.NO, quantity=10, price_cents=50
        )
        result = checker.check(sig, held)
        assert not result.approved
        assert result.layer == "bracket_concentration"
        assert "$ exposure" in result.reason

    def test_event_dollar_ceiling_resolver_independent(self):
        """DE2: without a Layer-3 resolver, per-event $ is bounded to the ceiling
        via reduce-to-fit on the COMPOUNDING path.

        Each leg is sized at 4% (under the 10% per-position cap), so all 3 clear
        the count cap AND Layer 1 — naively 12% on one correlated event. Pre-FU-2,
        with no group_resolver, nothing bounded the sum. The $ ceiling reduces the
        3rd leg so the event total lands at EXACTLY max_bracket_event_pct (not the
        naive 12%, and not the worst-case 3×10%=30%).
        """
        bank = 1_000_000  # $10k → 4%/leg = 40_000¢ = qty 800 @ 50¢; ceiling 100_000¢
        cfg = LimitConfig(max_position_pct=0.10, max_bracket_event_pct=0.10)  # no group_resolver
        checker = PositionLimitChecker(bankroll_cents=bank, config=cfg)
        held: list[Position] = []
        total = 0
        any_reduced = False
        for n in range(3):
            cid = f"KXBTC-26JUN0508-B62{n}50"
            r = checker.check(
                _signal(contract_id=cid, side=Side.NO, quantity=800, price_cents=50), held
            )
            assert r.approved  # count + Layer 1 admit all three
            any_reduced = any_reduced or r.reduced
            total += r.signal.quantity * 50
            held.append(
                _position(cid, side=Side.NO, quantity=r.signal.quantity, avg_entry_cents=50)
            )
        assert any_reduced  # the 3rd leg was reduced-to-fit, not blocked
        assert total == int(bank * cfg.max_bracket_event_pct)  # exactly 10%, not 12% / 30%

    def test_event_dollar_ceiling_blocks_maxed_single_leg(self):
        """A single leg already at the per-position cap consumes the whole event
        ceiling, so a 2nd leg on the event is blocked (the maxed-leg path)."""
        bank = 1_000_000
        cfg = LimitConfig(max_position_pct=0.10, max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(bankroll_cents=bank, config=cfg)
        held = [_position("KXBTC-26JUN0508-B62050", quantity=2000, avg_entry_cents=50)]  # 10%
        r = checker.check(
            _signal(
                contract_id="KXBTC-26JUN0508-B62150", side=Side.NO, quantity=10, price_cents=50
            ),
            held,
        )
        assert not r.approved
        assert r.layer == "bracket_concentration"

    def test_event_dollar_ceiling_per_event_independent(self):
        """One event at its $ ceiling does not constrain a different event."""
        cfg = LimitConfig(max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        held = [
            _position("KXBTC-26JUN0508-B62050", quantity=2000, avg_entry_cents=50)
        ]  # event at 10%
        sig = _signal(  # different date → different event → own ceiling
            contract_id="KXBTC-26JUN0511-B60050", side=Side.NO, quantity=10, price_cents=50
        )
        assert checker.check(sig, held).approved

    def test_max_bracket_event_pct_zero_disables_dollar_ceiling(self):
        """max_bracket_event_pct <= 0 turns off the $ ceiling (count cap unaffected)."""
        cfg = LimitConfig(  # open Layers 1/2/3 so only the bracket layer could bind
            max_position_pct=1.0,
            max_exposure_pct=1.0,
            max_correlation_pct=1.0,
            min_bankroll_reserve_pct=0.0,
            max_bracket_event_pct=0.0,
        )
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        held = [
            _position("KXBTC-26JUN0508-B62050", quantity=2000, avg_entry_cents=50)
        ]  # event at 10%
        # A 2nd NEW leg would push the event to 20%, but the $ ceiling is off.
        sig = _signal(
            contract_id="KXBTC-26JUN0508-B62150", side=Side.NO, quantity=2000, price_cents=50
        )
        result = checker.check(sig, held)
        assert result.approved
        assert not result.reduced

    def test_weather_event_dollar_ceiling_reduces_to_fit(self):
        """TC2: the $ ceiling covers WEATHER events too, not just crypto.

        A sub-zero KXLOW ladder (the WS1 negative-strike case) shares one event
        key; a leg that would push the event over the ceiling is reduced to fit.
        """
        cfg = LimitConfig(max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)  # ceiling 100_000¢
        held = [
            _position("KXLOWCHI-26JAN15-T-5", quantity=1600, avg_entry_cents=50)
        ]  # 80_000¢ = 8%
        sig = _signal(  # different (sub-zero) leg of the SAME event; wants 100_000¢, room 20_000¢
            contract_id="KXLOWCHI-26JAN15-T-10", side=Side.NO, quantity=2000, price_cents=50
        )
        result = checker.check(sig, held)
        assert result.approved
        assert result.reduced
        assert sig.quantity == 400  # 20_000¢ room / 50¢

    def test_event_dollar_ceiling_reduce_reports_all_passed_layer(self):
        """TC4: a 4c reduction does NOT short-circuit check() — it surfaces as
        reduced=True with the terminal layer label, distinct from a block."""
        cfg = LimitConfig(max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        held = [_position("KXBTC-26JUN0508-B62050", quantity=1600, avg_entry_cents=50)]  # 8%
        sig = _signal(
            contract_id="KXBTC-26JUN0508-B62150", side=Side.NO, quantity=2000, price_cents=50
        )
        result = checker.check(sig, held)
        assert result.approved and result.reduced
        assert result.layer == "all_passed"  # not "bracket_concentration" (that's the block label)

    def test_count_and_dollar_ceilings_compose(self):
        """TC6: both controls bind in one book — count blocks a 4th NEW leg while
        the $ ceiling reduces a 3rd that's within count but over the $ ceiling."""
        cfg = LimitConfig(max_position_pct=0.10, max_bracket_event_pct=0.10)
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        # 2 legs at 4.5% each (90_000¢ of the 100_000¢ ceiling used, count=2).
        held = [
            _position("KXBTC-26JUN0508-B62050", quantity=900, avg_entry_cents=50),
            _position("KXBTC-26JUN0508-B62150", quantity=900, avg_entry_cents=50),
        ]
        # 3rd NEW leg: within count (3 ≤ 3) but $ ceiling has only 10_000¢ room → reduced to 200.
        third = checker.check(
            _signal(
                contract_id="KXBTC-26JUN0508-B62250", side=Side.NO, quantity=900, price_cents=50
            ),
            held,
        )
        assert third.approved and third.reduced and third.signal.quantity == 200

    def test_bracket_event_pct_validation_boundaries(self):
        """TC5: > 1 rejected; 1.0 / 0.0 / negative (disable) all accepted."""
        with pytest.raises(ValueError, match="max_bracket_event_pct"):
            LimitConfig(max_bracket_event_pct=1.01)
        # boundary + disable sentinels are valid
        assert LimitConfig(max_bracket_event_pct=1.0).max_bracket_event_pct == 1.0
        assert LimitConfig(max_bracket_event_pct=0.0).max_bracket_event_pct == 0.0
        assert LimitConfig(max_bracket_event_pct=-0.5).max_bracket_event_pct == -0.5

    def test_bracket_event_pct_above_one_rejected(self):
        with pytest.raises(ValueError, match="max_bracket_event_pct"):
            LimitConfig(max_bracket_event_pct=1.5)

    def test_bracket_event_pct_nan_rejected(self):
        """NaN must be rejected at config time, not crash the hot path later.

        `nan > 1` is False, so a naive `> 1` check would let NaN through and then
        blow up at `int(bankroll * nan)` on the first scalar-bracket signal.
        """
        with pytest.raises(ValueError, match="max_bracket_event_pct"):
            LimitConfig(max_bracket_event_pct=float("nan"))

    def test_count_membership_is_case_insensitive(self):
        """Re-adding a held leg in a different case is NOT counted as a new leg.

        The event key is case-insensitive (upper-cased); the count membership
        test must match. 3 uppercase legs held, a lowercase re-add of leg 1 must
        be allowed (add-to-held), not rejected as a phantom 4th leg.
        """
        held = self._legs(
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-B62150",
            "KXBTC-26JUN0508-B62250",
        )
        sig = _signal(contract_id="kxbtc-26jun0508-b62050", side=Side.NO)  # same leg, lowercase
        assert self._checker().check(sig, held).approved

    def test_dollar_ceiling_binds_when_count_cap_disabled(self):
        """Disabling the COUNT cap (max_same_expiry_contracts<=0) must NOT disable
        the $ ceiling — the two controls are independent (FU-2 narrowed the old
        layer-wide <=0 off-switch to count-only)."""
        cfg = LimitConfig(
            max_same_expiry_contracts=0,  # count cap OFF
            max_position_pct=1.0,
            max_exposure_pct=1.0,
            max_correlation_pct=1.0,
            min_bankroll_reserve_pct=0.0,
            max_bracket_event_pct=0.10,  # $ ceiling still ON
        )
        checker = PositionLimitChecker(bankroll_cents=1_000_000, config=cfg)
        held = [_position("KXBTC-26JUN0508-B62050", quantity=2000, avg_entry_cents=50)]  # at 10%
        result = checker.check(
            _signal(
                contract_id="KXBTC-26JUN0508-B62150", side=Side.NO, quantity=10, price_cents=50
            ),
            held,
        )
        assert not result.approved  # $ ceiling blocks even with count cap off
        assert result.layer == "bracket_concentration"


# ============================================================
# Exit-bypass verification (2026-07-16 MLB NYMPHI flip hardening)
# ============================================================


class TestExitBypassVerification:
    """The exit bypass verifies exits instead of trusting metadata.

    Root cause of the 2026-07-16 MLB NYMPHI incident: full exits are
    complement-side BUYs. Untagged, they were reduced/blocked as entries
    (trapping an over-cap position); tagged-but-unverified, an oversized
    exit could close a position and FLIP the remainder into a fresh
    opposite-side entry that skipped every limit layer. The bypass now
    requires a held opposite-side position and clamps quantity to it.
    """

    def _checker(self) -> PositionLimitChecker:
        return PositionLimitChecker(bankroll_cents=100_000)

    def test_genuine_exit_bypasses_all_layers(self):
        """Exiting a way-over-cap position must never be blocked."""
        held = [
            _position(
                contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
                side=Side.YES,
                quantity=315,
                avg_entry_cents=55,
            )
        ]
        sig = _signal(
            contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
            side=Side.NO,
            quantity=315,
            price_cents=46,
        )
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, held)
        assert result.approved
        assert result.layer == "exit_bypass"
        assert sig.quantity == 315  # full close, no clamp needed
        assert not result.reduced

    def test_oversized_exit_clamped_to_held_quantity(self):
        """An exit may close a position but never flip it."""
        held = [
            _position(
                contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
                side=Side.NO,
                quantity=87,
                avg_entry_cents=24,
            )
        ]
        sig = _signal(
            contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
            side=Side.YES,
            quantity=315,
            price_cents=54,
        )
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, held)
        assert result.approved
        assert result.layer == "exit_bypass"
        assert sig.quantity == 87  # clamped: close-only
        assert result.reduced

    def test_exit_tag_without_position_falls_through_to_entry_checks(self):
        """No held position → the 'exit' is an entry and obeys entry limits."""
        sig = _signal(
            contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
            side=Side.NO,
            quantity=315,
            price_cents=54,
        )
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, [])
        # 315 × 54¢ = 170% of the $50 Layer-1 cap → reduced as an entry,
        # NOT waved through on the exit tag.
        assert result.layer != "exit_bypass"
        assert sig.quantity < 315

    def test_exit_tag_with_same_side_position_falls_through(self):
        """'Exiting' with MORE of the held side is adding, not exiting."""
        held = [
            _position(
                contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
                side=Side.NO,
                quantity=87,
                avg_entry_cents=24,
            )
        ]
        sig = _signal(
            contract_id="KXMLBGAME-26JUL161910NYMPHI-NYM",
            side=Side.NO,
            quantity=315,
            price_cents=54,
        )
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, held)
        assert result.layer != "exit_bypass"

    def test_buy_sell_paradigm_exit_bypasses(self):
        """The BUY/SELL complement works for the equities/futures paradigm."""
        held = [_position(contract_id="NG-FUT", side=Side.BUY, quantity=3, avg_entry_cents=50)]
        sig = _signal(contract_id="NG-FUT", side=Side.SELL, quantity=3, price_cents=50)
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, held)
        assert result.approved
        assert result.layer == "exit_bypass"

    def test_cross_paradigm_sides_are_not_complements(self):
        """Held BUY + a YES-tagged 'exit' is NOT a complement pair.

        A bare ``!=`` side comparison would have bypassed every limit layer
        here (panel review 2026-07-16) — the paradigms must not cross-match.
        """
        held = [_position(contract_id="TEST-01", side=Side.BUY, quantity=100, avg_entry_cents=50)]
        sig = _signal(contract_id="TEST-01", side=Side.YES, quantity=315, price_cents=54)
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, held)
        assert result.layer != "exit_bypass"
        assert sig.quantity < 315  # sized as an entry instead

    def test_split_positions_summed_for_clamp(self):
        """Held quantity sums across matching positions.

        The RiskManager merges external (OCaml DX) positions into the list,
        so one contract can legitimately appear more than once — the clamp
        must see the total, not the first entry.
        """
        held = [
            _position(contract_id="TEST-01", side=Side.YES, quantity=40),
            _position(contract_id="TEST-01", side=Side.YES, quantity=25),
        ]
        sig = _signal(contract_id="TEST-01", side=Side.NO, quantity=100, price_cents=50)
        sig.metadata = {"exit": True}
        result = self._checker().check(sig, held)
        assert result.approved
        assert result.layer == "exit_bypass"
        assert sig.quantity == 65  # clamped to the summed holding
        assert result.reduced

    def test_partial_exit_and_stop_loss_tags_still_bypass(self):
        """The pre-existing tags keep working for genuine exits."""
        for tag in ("partial_exit", "stop_loss"):
            held = [
                _position(
                    contract_id="TEST-EXIT-01",
                    side=Side.YES,
                    quantity=40,
                    avg_entry_cents=50,
                )
            ]
            sig = _signal(contract_id="TEST-EXIT-01", side=Side.NO, quantity=20, price_cents=50)
            sig.metadata = {tag: True}
            result = self._checker().check(sig, held)
            assert result.approved, tag
            assert result.layer == "exit_bypass", tag
            assert sig.quantity == 20, tag  # under held qty — untouched

"""Unit tests for the Festina order planner."""

from __future__ import annotations

from decimal import Decimal

from sibyl.trading.festina.executor import (
    OrderPlan,
    idempotency_key,
    make_override_hash,
    plan_orders,
)


# Convenience: build a plan with sane defaults and one varying input.
def _plan(**overrides) -> OrderPlan:
    base = {
        "target_weights": {},
        "current_positions": {},
        "prices_cents": {},
        "capital_dollars": 100_000.0,
    }
    base.update(overrides)
    return plan_orders(**base)


class TestNewPositions:
    def test_opens_position_when_target_nonzero_and_no_holding(self):
        # 10% target × $100k = $10k. AAPL @ $200 = 50 shares.
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={},
            prices_cents={"AAPL": 20000},
        )
        assert len(plan.orders) == 1
        order = plan.orders[0]
        assert order.ticker == "AAPL"
        assert order.side == "BUY"
        assert order.quantity == 50
        assert order.reason == "NEW_POSITION"
        assert order.notional_cents == 10_000_00  # $10k = 1,000,000 cents

    def test_increase_position_marked_with_increase_reason(self):
        # Already hold 30 AAPL; target 50 → buy 20 more.
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={"AAPL": 30},
            prices_cents={"AAPL": 20000},
        )
        assert plan.orders[0].quantity == 20
        assert plan.orders[0].reason == "INCREASE"


class TestSells:
    def test_trim_position_to_lower_target(self):
        # Hold 100, target 50 → sell 50.
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={"AAPL": 100},
            prices_cents={"AAPL": 20000},
        )
        order = plan.orders[0]
        assert order.side == "SELL"
        assert order.quantity == 50
        assert order.reason == "TRIM"

    def test_close_position_when_target_zero(self):
        plan = _plan(
            target_weights={},
            current_positions={"AAPL": 50},
            prices_cents={"AAPL": 20000},
        )
        order = plan.orders[0]
        assert order.side == "SELL"
        assert order.quantity == 50
        assert order.reason == "EXIT"


class TestVerdictOverrides:
    def test_exit_verdict_forces_close_even_with_positive_target(self):
        # Allocator wants 10% but operator marks EXIT — close it all.
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={"AAPL": 100},
            prices_cents={"AAPL": 20000},
            verdicts={"AAPL": "EXIT"},
        )
        order = plan.orders[0]
        assert order.side == "SELL"
        assert order.quantity == 100  # full close
        assert order.reason == "EXIT"

    def test_trim_verdict_actively_reduces_against_bullish_allocator(self):
        # Hold 50 (= 10% at $200/share, $100k capital). Allocator wants 20%
        # but TRIM verdict forces a 25% reduction → target = 0.10 × 0.75 = 0.075.
        # 0.075 × $100k = $7.5k = 37.5 → 37 shares. Sell 50-37 = 13.
        plan = _plan(
            target_weights={"AAPL": 0.20},
            current_positions={"AAPL": 50},
            prices_cents={"AAPL": 20000},
            verdicts={"AAPL": "TRIM"},
        )
        assert len(plan.orders) == 1
        order = plan.orders[0]
        assert order.side == "SELL"
        assert order.quantity == 13
        assert order.reason == "TRIM"

    def test_trim_with_zero_factor_preserves_no_buy_semantics(self):
        # With trim_reduction_factor=0, TRIM caps at current and never sells
        # actively — restoring the original "no buy" interpretation.
        plan = plan_orders(
            target_weights={"AAPL": 0.20},
            current_positions={"AAPL": 50},
            prices_cents={"AAPL": 20000},
            capital_dollars=100_000.0,
            verdicts={"AAPL": "TRIM"},
            trim_reduction_factor=0.0,
        )
        assert plan.orders == []  # current==target → no diff

    def test_trim_against_already_lower_allocator_target(self):
        # Allocator wants 5% (lower than 10% current). TRIM reduces by 25%
        # → trim_target = 0.075. min(0.05, 0.075) = 0.05 — allocator's
        # already-lower target wins. Sell 50 - 25 = 25.
        plan = _plan(
            target_weights={"AAPL": 0.05},
            current_positions={"AAPL": 50},
            prices_cents={"AAPL": 20000},
            verdicts={"AAPL": "TRIM"},
        )
        assert len(plan.orders) == 1
        assert plan.orders[0].quantity == 25

    def test_hold_verdict_doesnt_block_increase(self):
        # HOLD is permissive — allocator's increase passes through.
        plan = _plan(
            target_weights={"AAPL": 0.20},
            current_positions={"AAPL": 50},
            prices_cents={"AAPL": 20000},
            verdicts={"AAPL": "HOLD"},
        )
        assert len(plan.orders) == 1
        assert plan.orders[0].side == "BUY"
        assert plan.orders[0].quantity == 50  # 100 target - 50 current


class TestReduceOnly:
    def test_never_sells_more_than_held(self):
        # Synthetic state-drift: target says -100 shares but we only hold 30.
        # The planner should sell exactly 30, never short.
        plan = _plan(
            target_weights={},  # target 0 → wants to close
            current_positions={"AAPL": 30},
            prices_cents={"AAPL": 20000},
        )
        assert plan.orders[0].quantity == 30


class TestSkipPaths:
    def test_min_trade_dollars_skips_micro_orders(self):
        # Tiny target on a cheap stock: 0.04% × $100k = $40 notional,
        # @ $5/share = 8 shares × $5 = $40 — below default $50 threshold.
        # (A more expensive stock would round to 0 shares and be caught
        # by the zero-diff check first; this setup exercises min-trade.)
        plan = _plan(
            target_weights={"PENNY": 0.0004},
            current_positions={},
            prices_cents={"PENNY": 500},
        )
        assert plan.orders == []
        assert "PENNY" in plan.skipped_below_min_trade

    def test_no_price_skips_with_diagnostic(self):
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={},
            prices_cents={},  # no price for AAPL
        )
        assert plan.orders == []
        assert "AAPL" in plan.skipped_no_price

    def test_zero_target_zero_holding_silently_skipped(self):
        plan = _plan(
            target_weights={"AAPL": 0.0},
            current_positions={},
            prices_cents={"AAPL": 20000},
        )
        assert plan.orders == []
        assert "AAPL" in plan.skipped_zero_diff


class TestSortOrder:
    def test_sells_come_before_buys(self):
        # Mix of BUY and SELL — sells should hit first to free capital.
        plan = _plan(
            target_weights={"NEW": 0.10, "OLD": 0.0},
            current_positions={"OLD": 50},
            prices_cents={"NEW": 20000, "OLD": 20000},
        )
        assert [o.side for o in plan.orders] == ["SELL", "BUY"]

    def test_within_side_sorts_alphabetically(self):
        plan = _plan(
            target_weights={"BBB": 0.10, "AAA": 0.10, "CCC": 0.10},
            current_positions={},
            prices_cents={"AAA": 20000, "BBB": 20000, "CCC": 20000},
        )
        assert [o.ticker for o in plan.orders] == ["AAA", "BBB", "CCC"]


class TestFractionalShares:
    def test_allow_fractional_emits_decimal_quantity(self):
        # $10k @ $300/share = 33.333... shares. With fractional=True we
        # quantize to 4 places.
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={},
            prices_cents={"AAPL": 30000},
            allow_fractional=True,
        )
        assert isinstance(plan.orders[0].quantity, Decimal)
        assert plan.orders[0].quantity == Decimal("33.3333")

    def test_whole_shares_default_rounds_toward_zero(self):
        # 33.333... → 33 (never 34, to avoid overshooting target capital).
        plan = _plan(
            target_weights={"AAPL": 0.10},
            current_positions={},
            prices_cents={"AAPL": 30000},
        )
        assert plan.orders[0].quantity == 33


class TestTotals:
    def test_buy_and_sell_totals_track_orders(self):
        plan = _plan(
            target_weights={"NEW": 0.10, "OLD": 0.05},
            current_positions={"OLD": 100},  # currently 20% — trim to 5%
            prices_cents={"NEW": 20000, "OLD": 20000},
        )
        assert plan.total_buy_cents == 10_000_00  # NEW: 50 shares × $200 = $10k
        # OLD: 25 target shares (5% × $100k / $200), sell 75. 75 × $200 = $15k.
        assert plan.total_sell_cents == 15_000_00


class TestIdempotencyKey:
    def test_includes_run_ticker_side(self):
        assert idempotency_key(7, "AAPL", "BUY") == "festina:run=7:AAPL:BUY"
        assert idempotency_key(7, "AAPL", "SELL") == "festina:run=7:AAPL:SELL"

    def test_no_override_omits_ov_suffix_for_back_compat(self):
        # Empty override → key shape unchanged from prior versions, so any
        # ledger entries written before the override-hash change still
        # idempotency-match for runs without operator overrides.
        assert idempotency_key(7, "AAPL", "BUY", "") == "festina:run=7:AAPL:BUY"

    def test_override_hash_appended_when_present(self):
        key = idempotency_key(7, "AAPL", "BUY", "abc123def456")
        assert key == "festina:run=7:AAPL:BUY:ov=abc123def456"

    def test_same_overrides_produce_same_key(self):
        h1 = make_override_hash({"AAPL": "HOLD", "MSFT": "EXIT"})
        h2 = make_override_hash({"MSFT": "EXIT", "AAPL": "HOLD"})  # reordered
        # sort_keys=True normalizes — same key irrespective of insertion order.
        assert h1 == h2
        assert idempotency_key(7, "AAPL", "BUY", h1) == idempotency_key(7, "AAPL", "BUY", h2)

    def test_mutated_overrides_produce_different_key(self):
        # The whole point: change verdict → different hash → fresh ledger key.
        h_before = make_override_hash({"AAPL": "HOLD"})
        h_after = make_override_hash({"AAPL": "EXIT"})
        assert h_before != h_after
        key_before = idempotency_key(7, "AAPL", "BUY", h_before)
        key_after = idempotency_key(7, "AAPL", "BUY", h_after)
        assert key_before != key_after

    def test_different_runs_produce_different_keys(self):
        assert idempotency_key(1, "AAPL", "BUY") != idempotency_key(2, "AAPL", "BUY")


class TestOrderIntentShape:
    def test_records_target_and_current_weight(self):
        plan = _plan(
            target_weights={"AAPL": 0.20},
            current_positions={"AAPL": 50},  # 10% currently
            prices_cents={"AAPL": 20000},
        )
        order = plan.orders[0]
        assert order.target_weight == 0.20
        assert order.current_weight == 0.10


class TestAdditiveMode:
    """closeout_outside_universe=False leaves non-Festina positions alone."""

    def test_additive_mode_does_not_close_outside_positions(self):
        # Allocator targets only AAPL; broker has AAPL + 3 unrelated positions.
        # Default mode: 4 actions (3 EXITs + 1 BUY/INCREASE on AAPL).
        # Additive: 1 action (manage AAPL only).
        plan = plan_orders(
            target_weights={"AAPL": 0.10},
            current_positions={"AAPL": 30, "GOOG": 10, "MSFT": 5, "XOM": 20},
            prices_cents={"AAPL": 20000, "GOOG": 30000, "MSFT": 30000, "XOM": 10000},
            capital_dollars=100_000.0,
            closeout_outside_universe=False,
        )
        # Only AAPL touched.
        assert {o.ticker for o in plan.orders} <= {"AAPL"}
        # GOOG/MSFT/XOM not even in skip lists — they're not in the universe.
        assert "GOOG" not in plan.skipped_zero_diff
        assert "MSFT" not in plan.skipped_zero_diff

    def test_default_mode_closes_outside_positions(self):
        # Same setup with the default closeout_outside_universe=True.
        plan = plan_orders(
            target_weights={"AAPL": 0.10},
            current_positions={"AAPL": 30, "GOOG": 10, "MSFT": 5, "XOM": 20},
            prices_cents={"AAPL": 20000, "GOOG": 30000, "MSFT": 30000, "XOM": 10000},
            capital_dollars=100_000.0,
        )
        # AAPL increases, the other three EXIT.
        sells = [o for o in plan.orders if o.side == "SELL" and o.reason == "EXIT"]
        assert {o.ticker for o in sells} == {"GOOG", "MSFT", "XOM"}


class TestMakeOverrideHash:
    def test_empty_or_none_returns_empty_string(self):
        # Sentinel for "no overrides" — preserves back-compat key shape.
        assert make_override_hash(None) == ""
        assert make_override_hash({}) == ""

    def test_returns_12_char_hex(self):
        h = make_override_hash({"AAPL": "HOLD"})
        assert len(h) == 12
        assert all(c in "0123456789abcdef" for c in h)

    def test_dict_key_order_does_not_matter(self):
        # Critical: psycopg2 + Postgres JSONB round-trip can re-order keys.
        # sort_keys=True must normalize.
        h1 = make_override_hash({"AAPL": "HOLD", "MSFT": "TRIM", "XOM": "EXIT"})
        h2 = make_override_hash({"XOM": "EXIT", "AAPL": "HOLD", "MSFT": "TRIM"})
        h3 = make_override_hash({"MSFT": "TRIM", "XOM": "EXIT", "AAPL": "HOLD"})
        assert h1 == h2 == h3

    def test_changing_a_verdict_changes_the_hash(self):
        h_before = make_override_hash({"AAPL": "HOLD"})
        h_after = make_override_hash({"AAPL": "EXIT"})
        assert h_before != h_after

    def test_adding_a_ticker_changes_the_hash(self):
        h_before = make_override_hash({"AAPL": "HOLD"})
        h_after = make_override_hash({"AAPL": "HOLD", "MSFT": "TRIM"})
        assert h_before != h_after

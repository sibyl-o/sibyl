from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.rules import (
    bounded_size_cents,
    bracket_type_ok,
    cadence_of,
    confidence_asymmetry_side,
    edge_threshold_ok,
    kelly_size_cents,
    net_edge_cents_after_fees,
    spread_band_ok,
    staleness_ok,
)


class TestConfidenceAsymmetrySide:
    def test_model_more_confident_up_trades_yes(self):
        assert confidence_asymmetry_side(model_prob_cents=60, market_prob_cents=50) == "yes"

    def test_model_more_confident_down_trades_no(self):
        assert confidence_asymmetry_side(model_prob_cents=40, market_prob_cents=50) == "no"

    def test_model_less_extreme_than_market_skips(self):
        # market is MORE confident than the model in the up direction -> toxic, skip
        assert confidence_asymmetry_side(model_prob_cents=55, market_prob_cents=60) is None

    def test_model_exactly_50_never_trades(self):
        assert confidence_asymmetry_side(model_prob_cents=50, market_prob_cents=45) is None


class TestSpreadBandOk:
    def test_within_band(self):
        assert spread_band_ok(bid_cents=40, ask_cents=45) is True  # spread 5

    def test_too_tight(self):
        assert spread_band_ok(bid_cents=40, ask_cents=41) is False  # spread 1

    def test_too_wide(self):
        assert spread_band_ok(bid_cents=30, ask_cents=40) is False  # spread 10

    def test_boundaries_inclusive(self):
        assert spread_band_ok(bid_cents=40, ask_cents=42) is True  # spread 2
        assert spread_band_ok(bid_cents=40, ask_cents=48) is True  # spread 8


class TestStalenessOk:
    def test_hourly_fresh(self):
        assert staleness_ok(1.0, "hourly") is True

    def test_hourly_stale(self):
        assert staleness_ok(1.6, "hourly") is False

    def test_daily_fresh(self):
        assert staleness_ok(59.0, "daily") is True

    def test_daily_stale(self):
        assert staleness_ok(61.0, "daily") is False


class TestCadenceOf:
    def test_daily_btc(self):
        assert cadence_of("KXBTCD-26JAN02-B65000") == "daily"

    def test_hourly_btc(self):
        assert cadence_of("KXBTC-26JAN02-B65000") == "hourly"

    def test_hourly_eth(self):
        assert cadence_of("KXETH-26JAN0214-B3000") == "hourly"

    def test_daily_eth_is_daily_not_hourly(self):
        # panel-review fix: a daily-ETH series must classify as daily (60s
        # staleness), not hourly (1.5s) — the old startswith("KXBTCD") missed it.
        assert cadence_of("KXETHD-26JAN02-B3000") == "daily"


class TestBracketTypeOk:
    def test_between_ok(self):
        assert bracket_type_ok("between") is True

    def test_greater_blocked(self):
        assert bracket_type_ok("greater") is False

    def test_less_blocked(self):
        assert bracket_type_ok("less") is False


class TestNetEdgeCentsAfterFees:
    def test_yes_side_gross_minus_fees(self):
        # model says 60, we'd pay 50 (the ask) -> gross 10, fee 3 -> net 7
        assert net_edge_cents_after_fees(60, entry_price_cents=50, side="yes", fee_cents=3) == 7

    def test_no_side_gross_minus_fees(self):
        # model says 40 (i.e. NO fair value 60), we'd pay 55 for NO -> gross 5, fee 2 -> net 3
        assert net_edge_cents_after_fees(40, entry_price_cents=55, side="no", fee_cents=2) == 3


class TestEdgeThresholdOk:
    def test_meets_floor_of_6(self):
        assert edge_threshold_ok(net_edge_cents=6, spread_cents=2) is True  # max(6, 3)=6

    def test_below_floor(self):
        assert edge_threshold_ok(net_edge_cents=5, spread_cents=2) is False

    def test_wide_spread_raises_bar(self):
        # spread 8 -> bar is max(6, round(1.5*8))=12
        assert edge_threshold_ok(net_edge_cents=11, spread_cents=8) is False
        assert edge_threshold_ok(net_edge_cents=12, spread_cents=8) is True


class TestKellySizeCents:
    def test_positive_edge_sizes_up_to_cap(self):
        # p=0.5, edge_prob=0.10 -> f = 0.10/0.5 = 0.20, under the 0.25 cap
        got = kelly_size_cents(edge_prob=0.10, price_cents=50, bankroll_cents=10_000)
        assert got == round(0.20 * 10_000)

    def test_capped_at_kelly_fraction(self):
        # p=0.1, edge_prob=0.5 -> f_raw = 0.5/0.9 = 0.555, capped at 0.25
        got = kelly_size_cents(edge_prob=0.5, price_cents=10, bankroll_cents=10_000)
        assert got == round(0.25 * 10_000)

    def test_nonpositive_edge_sizes_zero(self):
        assert kelly_size_cents(edge_prob=0.0, price_cents=50, bankroll_cents=10_000) == 0
        assert kelly_size_cents(edge_prob=-0.05, price_cents=50, bankroll_cents=10_000) == 0

    def test_degenerate_price_sizes_zero(self):
        assert kelly_size_cents(edge_prob=0.1, price_cents=0, bankroll_cents=10_000) == 0
        assert kelly_size_cents(edge_prob=0.1, price_cents=100, bankroll_cents=10_000) == 0


class TestBoundedSizeCents:
    def test_kelly_is_the_binding_constraint(self):
        got = bounded_size_cents(
            kelly_cents=500, visible_depth_contracts=1000, price_cents=50, max_leg_cents=2_500
        )
        assert got == 500

    def test_depth_is_the_binding_constraint(self):
        # 0.25 * 10 contracts * 50c = 125c depth cap, below the 500c Kelly ask
        got = bounded_size_cents(
            kelly_cents=500, visible_depth_contracts=10, price_cents=50, max_leg_cents=2_500
        )
        assert got == 125

    def test_max_leg_is_the_binding_constraint(self):
        got = bounded_size_cents(
            kelly_cents=5_000, visible_depth_contracts=10_000, price_cents=50, max_leg_cents=2_500
        )
        assert got == 2_500

    def test_never_negative(self):
        got = bounded_size_cents(
            kelly_cents=-10, visible_depth_contracts=10, price_cents=50, max_leg_cents=2_500
        )
        assert got == 0

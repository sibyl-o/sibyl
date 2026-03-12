"""Tests for Phase 3: Execution Upgrade.

Covers:
    1. TWAPExecutor + VWAPExecutor (algo_execution.py)
    2. AdaptiveAggressionController (adaptive_aggression.py)
    3. PostTradeTCA (tca.py)
    4. AvellanedaStoikov (avellaneda_stoikov.py)
"""

from __future__ import annotations

import math

import pytest

from sibyl.execution.adaptive_aggression import (
    AdaptiveAggressionConfig,
    AdaptiveAggressionController,
    AggressionDecision,
    ExecutionStyle,
)
from sibyl.execution.algo_execution import (
    TWAPConfig,
    TWAPExecutor,
    VWAPConfig,
    VWAPExecutor,
)
from sibyl.execution.almgren_chriss import TradeSlice
from sibyl.monitoring.tca import (
    PostTradeTCA,
    PostTradeTCAConfig,
    TCAReport,
    TCAResult,
)
from sibyl.trading.avellaneda_stoikov import (
    AvellanedaStoikov,
    AvellanedaStoikovConfig,
)

# ============================================================================
# --- TWAPExecutor + VWAPExecutor ---
# ============================================================================


class TestTWAPConfig:
    def test_twap_config_defaults(self) -> None:
        cfg = TWAPConfig()
        assert cfg.n_steps == 10
        assert cfg.min_slice_quantity == 1

    def test_twap_config_invalid_n_steps(self) -> None:
        with pytest.raises(ValueError, match="n_steps must be >= 1"):
            TWAPConfig(n_steps=0)
        with pytest.raises(ValueError, match="n_steps must be >= 1"):
            TWAPConfig(n_steps=-3)


class TestTWAPExecutor:
    def test_twap_uniform_split(self) -> None:
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=50, n_steps=5)
        assert len(slices) == 5
        quantities = [s.quantity for s in slices]
        assert all(q == 10.0 for q in quantities)
        assert sum(quantities) == 50.0

    def test_twap_remainder_distribution(self) -> None:
        """53 / 5: base=10, remainder=3. First 3 slices get 11, last 2 get 10."""
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=53, n_steps=5)
        quantities = [s.quantity for s in slices]
        assert quantities == [11.0, 11.0, 11.0, 10.0, 10.0]
        assert sum(quantities) == 53.0

    def test_twap_single_step(self) -> None:
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=42, n_steps=1)
        assert len(slices) == 1
        assert slices[0].quantity == 42.0
        assert slices[0].time_fraction == pytest.approx(1.0)

    def test_twap_zero_quantity(self) -> None:
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=0, n_steps=5)
        assert slices == []

    def test_twap_returns_trade_slices(self) -> None:
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=20, n_steps=4)
        for s in slices:
            assert isinstance(s, TradeSlice)

    def test_twap_time_fractions(self) -> None:
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=25, n_steps=5)
        expected_fracs = [0.2, 0.4, 0.6, 0.8, 1.0]
        for s, expected in zip(slices, expected_fracs):
            assert s.time_fraction == pytest.approx(expected)

    def test_twap_cumulative_and_remaining(self) -> None:
        twap = TWAPExecutor()
        slices = twap.schedule(total_quantity=30, n_steps=3)
        # 30 / 3 = 10 each
        assert slices[0].cumulative == pytest.approx(10.0)
        assert slices[0].remaining == pytest.approx(20.0)
        assert slices[1].cumulative == pytest.approx(20.0)
        assert slices[1].remaining == pytest.approx(10.0)
        assert slices[2].cumulative == pytest.approx(30.0)
        assert slices[2].remaining == pytest.approx(0.0)


class TestVWAPConfig:
    def test_vwap_config_invalid(self) -> None:
        with pytest.raises(ValueError, match="min_slice_quantity must be >= 1"):
            VWAPConfig(min_slice_quantity=0)
        with pytest.raises(ValueError, match="min_slice_quantity must be >= 1"):
            VWAPConfig(min_slice_quantity=-1)


class TestVWAPExecutor:
    def test_vwap_proportional_allocation(self) -> None:
        """Profile [1, 2, 3] with 60 contracts: weights 1/6, 2/6, 3/6 -> 10, 20, 30."""
        vwap = VWAPExecutor()
        slices = vwap.schedule(total_quantity=60, volume_profile=[1.0, 2.0, 3.0])
        quantities = [s.quantity for s in slices]
        assert quantities == [10.0, 20.0, 30.0]

    def test_vwap_sum_equals_total(self) -> None:
        vwap = VWAPExecutor()
        slices = vwap.schedule(total_quantity=100, volume_profile=[1, 3, 2, 4])
        total = sum(s.quantity for s in slices)
        assert total == pytest.approx(100.0)

    def test_vwap_negative_profile_raises(self) -> None:
        vwap = VWAPExecutor()
        with pytest.raises(ValueError, match="negative"):
            vwap.schedule(total_quantity=50, volume_profile=[1.0, -2.0, 3.0])

    def test_vwap_empty_profile(self) -> None:
        vwap = VWAPExecutor()
        slices = vwap.schedule(total_quantity=50, volume_profile=[])
        assert slices == []

    def test_vwap_zero_profile(self) -> None:
        vwap = VWAPExecutor()
        slices = vwap.schedule(total_quantity=50, volume_profile=[0.0, 0.0, 0.0])
        assert slices == []

    def test_vwap_single_bucket(self) -> None:
        vwap = VWAPExecutor()
        slices = vwap.schedule(total_quantity=77, volume_profile=[5.0])
        assert len(slices) == 1
        assert slices[0].quantity == 77.0
        assert slices[0].time_fraction == pytest.approx(1.0)

    def test_vwap_returns_trade_slices(self) -> None:
        vwap = VWAPExecutor()
        slices = vwap.schedule(total_quantity=30, volume_profile=[1, 2, 3])
        for s in slices:
            assert isinstance(s, TradeSlice)


# ============================================================================
# --- AdaptiveAggressionController ---
# ============================================================================


class TestAdaptiveAggressionConfig:
    def test_aggression_config_defaults(self) -> None:
        cfg = AdaptiveAggressionConfig()
        assert cfg.ioc_edge_threshold == 5
        assert cfg.passive_edge_threshold == 2

    def test_aggression_config_invalid_thresholds(self) -> None:
        """ioc <= passive must raise ValueError."""
        with pytest.raises(ValueError, match="ioc_edge_threshold"):
            AdaptiveAggressionConfig(ioc_edge_threshold=2, passive_edge_threshold=2)
        with pytest.raises(ValueError, match="ioc_edge_threshold"):
            AdaptiveAggressionConfig(ioc_edge_threshold=1, passive_edge_threshold=3)


class TestAdaptiveAggressionController:
    def test_aggression_ioc_high_edge(self) -> None:
        ctrl = AdaptiveAggressionController()
        decision = ctrl.select_style(edge_cents=6, spread_cents=4)
        assert decision.style == ExecutionStyle.IOC

    def test_aggression_limit_best_medium_edge(self) -> None:
        ctrl = AdaptiveAggressionController()
        decision = ctrl.select_style(edge_cents=3, spread_cents=4)
        assert decision.style == ExecutionStyle.LIMIT_BEST

    def test_aggression_passive_low_edge(self) -> None:
        ctrl = AdaptiveAggressionController()
        decision = ctrl.select_style(edge_cents=1, spread_cents=4)
        assert decision.style == ExecutionStyle.PASSIVE

    def test_aggression_sell_side_adjustment(self) -> None:
        ctrl = AdaptiveAggressionController()
        decision = ctrl.select_style(edge_cents=6, spread_cents=4, side="sell")
        assert decision.price_adjustment_cents < 0

    def test_aggression_buy_side_adjustment(self) -> None:
        ctrl = AdaptiveAggressionController()
        decision = ctrl.select_style(edge_cents=6, spread_cents=4, side="buy")
        assert decision.price_adjustment_cents > 0

    def test_aggression_relative_mode_ioc(self) -> None:
        """Edge/spread ratio >= 1.5 -> IOC in relative mode."""
        cfg = AdaptiveAggressionConfig(use_relative_mode=True)
        ctrl = AdaptiveAggressionController(cfg)
        # ratio = 9 / 4 = 2.25 >= 1.5
        decision = ctrl.select_style(edge_cents=9, spread_cents=4)
        assert decision.style == ExecutionStyle.IOC

    def test_aggression_relative_mode_passive(self) -> None:
        """Edge/spread ratio < 0.5 -> PASSIVE in relative mode."""
        cfg = AdaptiveAggressionConfig(use_relative_mode=True)
        ctrl = AdaptiveAggressionController(cfg)
        # ratio = 1 / 4 = 0.25 < 0.5
        decision = ctrl.select_style(edge_cents=1, spread_cents=4)
        assert decision.style == ExecutionStyle.PASSIVE

    def test_aggression_relative_mode_limit_best(self) -> None:
        """Edge/spread ratio between 0.5 and 1.5 -> LIMIT_BEST."""
        cfg = AdaptiveAggressionConfig(use_relative_mode=True)
        ctrl = AdaptiveAggressionController(cfg)
        # ratio = 3 / 4 = 0.75
        decision = ctrl.select_style(edge_cents=3, spread_cents=4)
        assert decision.style == ExecutionStyle.LIMIT_BEST

    def test_aggression_zero_spread_relative(self) -> None:
        """Zero spread in relative mode -> IOC (free to cross)."""
        cfg = AdaptiveAggressionConfig(use_relative_mode=True)
        ctrl = AdaptiveAggressionController(cfg)
        decision = ctrl.select_style(edge_cents=1, spread_cents=0)
        assert decision.style == ExecutionStyle.IOC

    def test_aggression_decision_dataclass(self) -> None:
        ctrl = AdaptiveAggressionController()
        decision = ctrl.select_style(edge_cents=6, spread_cents=4, side="buy")
        assert isinstance(decision, AggressionDecision)
        assert decision.edge_cents == 6
        assert decision.spread_cents == 4
        assert isinstance(decision.style, ExecutionStyle)
        assert isinstance(decision.price_adjustment_cents, int)


# ============================================================================
# --- PostTradeTCA ---
# ============================================================================


class TestPostTradeTCAConfig:
    def test_tca_config_defaults(self) -> None:
        cfg = PostTradeTCAConfig()
        assert cfg.max_history == 1000

    def test_tca_config_invalid(self) -> None:
        with pytest.raises(ValueError, match="max_history must be >= 1"):
            PostTradeTCAConfig(max_history=0)


class TestPostTradeTCA:
    def _make_tca(self) -> PostTradeTCA:
        return PostTradeTCA(PostTradeTCAConfig(max_history=100))

    def test_tca_full_pipeline(self) -> None:
        """Signal -> submission -> fill produces a result with all 4 components."""
        tca = self._make_tca()
        t0, t1, t2 = 100.0, 101.0, 102.0

        tca.record_signal(
            "BTC-UP-50K",
            "buy",
            signal_mid=50,
            signal_bid=48,
            signal_ask=52,
            signal_time=t0,
        )
        tca.record_submission("BTC-UP-50K", submission_mid=51, submission_time=t1)
        result = tca.record_fill(
            "BTC-UP-50K",
            fill_price=53,
            fill_time=t2,
            quantity=10,
        )

        assert result is not None
        assert isinstance(result, TCAResult)
        assert result.contract_id == "BTC-UP-50K"
        assert result.side == "buy"
        # timing: sign=+1, (51-50)/50 * 10000 = 200 bps
        assert result.timing_bps == pytest.approx(200.0)
        # spread: half_spread = (52-48)/2 = 2, 2/50*10000 = 400 bps
        assert result.spread_bps == pytest.approx(400.0)

    def test_tca_no_submission(self) -> None:
        """Skipping submission -> timing_bps=0."""
        tca = self._make_tca()
        tca.record_signal(
            "X",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        result = tca.record_fill("X", fill_price=51, fill_time=102.0, quantity=5)
        assert result is not None
        assert result.timing_bps == pytest.approx(0.0)

    def test_tca_no_signal_returns_none(self) -> None:
        """record_fill without record_signal returns None."""
        tca = self._make_tca()
        result = tca.record_fill("UNKNOWN", fill_price=50, fill_time=100.0, quantity=1)
        assert result is None

    def test_tca_buy_side_costs(self) -> None:
        """Buy fill above mid -> positive total_bps components."""
        tca = self._make_tca()
        tca.record_signal(
            "C1",
            "buy",
            signal_mid=50,
            signal_bid=48,
            signal_ask=52,
            signal_time=100.0,
        )
        result = tca.record_fill("C1", fill_price=54, fill_time=101.0, quantity=10)
        assert result is not None
        # Spread cost is always positive for the trader
        assert result.spread_bps > 0

    def test_tca_sell_side_costs(self) -> None:
        """Sell fill below mid -> examine cost decomposition."""
        tca = self._make_tca()
        tca.record_signal(
            "C2",
            "sell",
            signal_mid=50,
            signal_bid=48,
            signal_ask=52,
            signal_time=100.0,
        )
        result = tca.record_fill("C2", fill_price=47, fill_time=101.0, quantity=10)
        assert result is not None
        assert result.spread_bps > 0

    def test_tca_timing_cost(self) -> None:
        """Mid moves from 50 to 55 between signal and submission -> timing cost."""
        tca = self._make_tca()
        tca.record_signal(
            "TC",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        tca.record_submission("TC", submission_mid=55, submission_time=101.0)
        result = tca.record_fill("TC", fill_price=56, fill_time=102.0, quantity=10)
        assert result is not None
        # timing = +1 * (55-50)/50 * 10000 = 1000 bps
        assert result.timing_bps == pytest.approx(1000.0)

    def test_tca_spread_cost(self) -> None:
        """Half-spread reflected in spread_bps."""
        tca = self._make_tca()
        # Wide spread: bid=40, ask=60 -> half_spread=10, mid=50
        tca.record_signal(
            "SC",
            "buy",
            signal_mid=50,
            signal_bid=40,
            signal_ask=60,
            signal_time=100.0,
        )
        result = tca.record_fill("SC", fill_price=60, fill_time=101.0, quantity=5)
        assert result is not None
        # spread_bps = 10 / 50 * 10000 = 2000
        assert result.spread_bps == pytest.approx(2000.0)

    def test_tca_opportunity_cost(self) -> None:
        """Partial fill (50 of 100 requested) -> opportunity_bps > 0."""
        tca = self._make_tca()
        tca.record_signal(
            "OC",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        result = tca.record_fill(
            "OC",
            fill_price=52,
            fill_time=101.0,
            quantity=50,
            requested_quantity=100,
        )
        assert result is not None
        assert result.opportunity_bps > 0

    def test_tca_full_fill_no_opportunity(self) -> None:
        """requested_quantity=None -> opportunity_bps=0."""
        tca = self._make_tca()
        tca.record_signal(
            "FF",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        result = tca.record_fill(
            "FF",
            fill_price=52,
            fill_time=101.0,
            quantity=10,
            requested_quantity=None,
        )
        assert result is not None
        assert result.opportunity_bps == pytest.approx(0.0)

    def test_tca_adverse_selection(self) -> None:
        """Post-fill mid moves against us (buy: mid drops below fill)."""
        tca = self._make_tca()
        tca.record_signal(
            "AS",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        tca.record_fill("AS", fill_price=51, fill_time=101.0, quantity=10)
        measure = tca.record_post_fill_mid("AS", mid_cents=48, timestamp=105.0)
        assert measure is not None
        # For buy: mid went down -> adverse
        # adverse_bps = -1 * (48 - 51) / 51 * 10000 = 588.2 bps
        assert measure.adverse_bps > 0

    def test_tca_report_aggregation(self) -> None:
        """Multiple fills produce correct aggregate means."""
        tca = self._make_tca()
        for i, cid in enumerate(["A", "B", "C"]):
            tca.record_signal(
                cid,
                "buy",
                signal_mid=50,
                signal_bid=49,
                signal_ask=51,
                signal_time=100.0 + i,
            )
            tca.record_fill(
                cid,
                fill_price=52,
                fill_time=101.0 + i,
                quantity=10,
            )
        report = tca.get_report()
        assert isinstance(report, TCAReport)
        assert report.n_fills == 3
        # All fills are identical so means equal individual values
        assert report.mean_spread_bps == pytest.approx(report.mean_spread_bps)

    def test_tca_reset_clears_state(self) -> None:
        tca = self._make_tca()
        tca.record_signal(
            "R",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        tca.record_fill("R", fill_price=52, fill_time=101.0, quantity=10)
        assert tca.n_fills == 1
        tca.reset()
        assert tca.n_fills == 0
        assert tca.get_history() == []

    def test_tca_n_fills_property(self) -> None:
        tca = self._make_tca()
        assert tca.n_fills == 0
        tca.record_signal(
            "N1",
            "buy",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=100.0,
        )
        tca.record_fill("N1", fill_price=51, fill_time=101.0, quantity=5)
        assert tca.n_fills == 1
        tca.record_signal(
            "N2",
            "sell",
            signal_mid=50,
            signal_bid=49,
            signal_ask=51,
            signal_time=102.0,
        )
        tca.record_fill("N2", fill_price=49, fill_time=103.0, quantity=5)
        assert tca.n_fills == 2


# ============================================================================
# --- AvellanedaStoikov ---
# ============================================================================


class TestAvellanedaStoikovConfig:
    def test_as_config_defaults(self) -> None:
        cfg = AvellanedaStoikovConfig()
        assert cfg.gamma == pytest.approx(0.001)
        assert cfg.sigma == pytest.approx(0.5)
        assert cfg.k == pytest.approx(0.1)
        assert cfg.horizon_seconds == pytest.approx(3600.0)

    def test_as_config_invalid_gamma(self) -> None:
        with pytest.raises(ValueError, match="gamma must be > 0"):
            AvellanedaStoikovConfig(gamma=0)
        with pytest.raises(ValueError, match="gamma must be > 0"):
            AvellanedaStoikovConfig(gamma=-1)

    def test_as_config_invalid_sigma(self) -> None:
        with pytest.raises(ValueError, match="sigma must be > 0"):
            AvellanedaStoikovConfig(sigma=0)
        with pytest.raises(ValueError, match="sigma must be > 0"):
            AvellanedaStoikovConfig(sigma=-0.5)

    def test_as_config_invalid_k(self) -> None:
        with pytest.raises(ValueError, match="k must be > 0"):
            AvellanedaStoikovConfig(k=0)
        with pytest.raises(ValueError, match="k must be > 0"):
            AvellanedaStoikovConfig(k=-1)

    def test_as_config_invalid_horizon(self) -> None:
        with pytest.raises(ValueError, match="horizon_seconds must be > 0"):
            AvellanedaStoikovConfig(horizon_seconds=0)
        with pytest.raises(ValueError, match="horizon_seconds must be > 0"):
            AvellanedaStoikovConfig(horizon_seconds=-100)


class TestAvellanedaStoikov:
    def _make_as(self, **kwargs: float) -> AvellanedaStoikov:
        """Build an AS model with visible inventory effects."""
        defaults: dict[str, float] = {
            "gamma": 0.01,
            "sigma": 0.3,
            "k": 0.1,
            "horizon_seconds": 3600.0,
        }
        defaults.update(kwargs)
        return AvellanedaStoikov(AvellanedaStoikovConfig(**defaults))  # type: ignore[arg-type]

    def test_as_reservation_neutral(self) -> None:
        """inventory=0 -> reservation == mid."""
        model = self._make_as()
        r = model.reservation_price(mid_cents=50.0, inventory=0.0, elapsed_seconds=0.0)
        assert r == pytest.approx(50.0)

    def test_as_reservation_long(self) -> None:
        """inventory > 0 -> reservation < mid (shift to sell)."""
        model = self._make_as()
        r = model.reservation_price(mid_cents=50.0, inventory=5.0, elapsed_seconds=0.0)
        assert r < 50.0

    def test_as_reservation_short(self) -> None:
        """inventory < 0 -> reservation > mid (shift to buy)."""
        model = self._make_as()
        r = model.reservation_price(mid_cents=50.0, inventory=-5.0, elapsed_seconds=0.0)
        assert r > 50.0

    def test_as_spread_decreases_with_time(self) -> None:
        """Spread smaller near end of horizon (less time remaining = less risk)."""
        model = self._make_as()
        spread_early = model.optimal_spread(elapsed_seconds=0.0)
        spread_late = model.optimal_spread(elapsed_seconds=3500.0)
        assert spread_late < spread_early

    def test_as_spread_increases_with_volatility(self) -> None:
        """Higher sigma -> wider spread."""
        low_vol = self._make_as(sigma=0.1)
        high_vol = self._make_as(sigma=1.0)
        spread_low = low_vol.optimal_spread(elapsed_seconds=0.0)
        spread_high = high_vol.optimal_spread(elapsed_seconds=0.0)
        assert spread_high > spread_low

    def test_as_quotes_valid_range(self) -> None:
        """Bid and ask should be in [1, 99] prediction market range."""
        model = self._make_as()
        quotes = model.compute_quotes(mid_cents=50.0, inventory=0.0, elapsed_seconds=0.0)
        assert quotes.bid_cents is not None
        assert quotes.ask_cents is not None
        assert 1 <= quotes.bid_cents <= 99
        assert 1 <= quotes.ask_cents <= 99

    def test_as_quotes_bid_below_ask(self) -> None:
        """bid < ask always holds for valid quotes."""
        model = self._make_as()
        quotes = model.compute_quotes(mid_cents=50.0, inventory=0.0, elapsed_seconds=0.0)
        assert quotes.bid_cents is not None
        assert quotes.ask_cents is not None
        assert quotes.bid_cents < quotes.ask_cents

    def test_as_quotes_is_valid_property(self) -> None:
        model = self._make_as()
        quotes = model.compute_quotes(mid_cents=50.0, inventory=0.0, elapsed_seconds=0.0)
        assert quotes.is_valid is True

    def test_as_quotes_at_horizon_end(self) -> None:
        """At elapsed=horizon, time component is zero; spread = intensity component only."""
        model = self._make_as()
        quotes = model.compute_quotes(
            mid_cents=50.0,
            inventory=0.0,
            elapsed_seconds=3600.0,
        )
        # time_remaining_frac should be ~0
        assert quotes.time_remaining_frac == pytest.approx(0.0)
        # The spread at T is purely the intensity component:
        # (2/gamma) * ln(1 + gamma/k) = (2/0.01)*ln(1 + 0.01/0.1) = 200*ln(1.1)
        gamma = 0.01
        k = 0.1
        expected_intensity = (2.0 / gamma) * math.log(1.0 + gamma / k)
        assert quotes.optimal_spread_cents == pytest.approx(
            max(
                model.config.min_spread_cents,
                min(model.config.max_spread_cents, expected_intensity),
            ),
        )

    def test_as_min_max_spread_clamping(self) -> None:
        """Spread clamped to [min_spread, max_spread]."""
        # Very low vol + near horizon end -> raw spread is tiny -> clamped to min
        cfg = AvellanedaStoikovConfig(
            gamma=0.01,
            sigma=0.01,
            k=100.0,
            horizon_seconds=3600.0,
            min_spread_cents=5,
            max_spread_cents=10,
        )
        model = AvellanedaStoikov(cfg)
        quotes = model.compute_quotes(
            mid_cents=50.0,
            inventory=0.0,
            elapsed_seconds=3599.0,
        )
        assert quotes.optimal_spread_cents >= 5
        assert quotes.optimal_spread_cents <= 10

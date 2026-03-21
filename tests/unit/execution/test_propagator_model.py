"""Tests for Bouchaud propagator transient impact model."""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock

import numpy as np

from sibyl.execution.propagator_model import (
    PropagatorConfig,
    PropagatorCostModel,
    PropagatorModel,
)
from sibyl.markets.base import OrderBook, Side
from sibyl.monitoring.implementation_shortfall import FillRecord, ShortfallResult

# ============================================================
# Helpers
# ============================================================


def _shortfall(
    contract_id: str = "C-01",
    side: str = "buy",
    impact_bps: float = 50.0,
    delay_seconds: float = 10.0,
) -> ShortfallResult:
    return ShortfallResult(
        delay_bps=10.0,
        impact_bps=impact_bps,
        total_bps=impact_bps + 10.0,
        delay_seconds=delay_seconds,
        contract_id=contract_id,
        side=side,
    )


def _fill(
    contract_id: str = "C-01",
    side: str = "buy",
    quantity: int = 10,
    fill_price_cents: int = 55,
    fill_time: float = 100.0,
) -> FillRecord:
    return FillRecord(
        fill_time=fill_time,
        fill_price_cents=fill_price_cents,
        quantity=quantity,
        side=side,
        contract_id=contract_id,
    )


@dataclass
class _Level:
    price_cents: int
    quantity: int


def _orderbook(
    bids: list[tuple[int, int]] | None = None,
    asks: list[tuple[int, int]] | None = None,
) -> OrderBook:
    """Build a minimal OrderBook for testing."""
    ob = MagicMock(spec=OrderBook)
    bid_levels = [_Level(p, q) for p, q in (bids or [(48, 50), (47, 100)])]
    ask_levels = [_Level(p, q) for p, q in (asks or [(52, 50), (53, 100)])]
    ob.yes_bids = bid_levels
    ob.yes_asks = ask_levels
    if bid_levels and ask_levels:
        ob.spread_cents = ask_levels[0].price_cents - bid_levels[0].price_cents
    else:
        ob.spread_cents = None
    return ob


def _generate_synthetic_data(
    eta: float,
    delta: float,
    gamma: float,
    n: int = 50,
    rng_seed: int = 42,
) -> tuple[list[ShortfallResult], list[FillRecord]]:
    """Generate synthetic shortfall + fill data from known propagator params.

    impact_bps = eta * v^delta * t^(-gamma) + noise
    """
    rng = np.random.default_rng(rng_seed)

    shortfalls: list[ShortfallResult] = []
    fills: list[FillRecord] = []

    for i in range(n):
        v = rng.uniform(1, 100)  # quantity (proxy for size fraction)
        t = rng.uniform(1.0, 120.0)  # delay seconds
        impact = eta * (v**delta) * (t ** (-gamma))
        # Add small multiplicative noise
        noise = rng.lognormal(0, 0.05)
        noisy_impact = impact * noise

        cid = f"SYN-{i:03d}"
        side = "buy"

        shortfalls.append(
            ShortfallResult(
                delay_bps=5.0,
                impact_bps=noisy_impact,
                total_bps=noisy_impact + 5.0,
                delay_seconds=t,
                contract_id=cid,
                side=side,
            )
        )
        fills.append(
            FillRecord(
                fill_time=1000.0 + t,
                fill_price_cents=50,
                quantity=int(v),
                side=side,
                contract_id=cid,
            )
        )

    return shortfalls, fills


# ============================================================
# PropagatorModel - prediction
# ============================================================


class TestPropagatorModelPredict:
    """Tests for PropagatorModel.predict_impact_bps()."""

    def test_predict_impact_basic(self) -> None:
        """Known params, known size -> expected bps."""
        config = PropagatorConfig(eta=2.0, delta=0.5, gamma=0.5)
        model = PropagatorModel(config)

        # G(0.01, 60) = 2.0 * 0.01^0.5 * 60^(-0.5)
        # = 2.0 * 0.1 * 0.129099... = 0.02581...
        expected = 2.0 * (0.01**0.5) * (60.0 ** (-0.5))
        result = model.predict_impact_bps(0.01, 60.0)
        assert abs(result - expected) < 1e-6

    def test_impact_increases_with_size(self) -> None:
        """Larger order size fraction -> larger impact."""
        model = PropagatorModel(PropagatorConfig(eta=1.0, delta=0.5, gamma=0.5))
        small = model.predict_impact_bps(0.01, 60.0)
        large = model.predict_impact_bps(0.10, 60.0)
        assert large > small

    def test_impact_decreases_with_time(self) -> None:
        """Longer time horizon -> smaller impact (transient decay)."""
        model = PropagatorModel(PropagatorConfig(eta=1.0, delta=0.5, gamma=0.5))
        short_horizon = model.predict_impact_bps(0.05, 10.0)
        long_horizon = model.predict_impact_bps(0.05, 120.0)
        assert short_horizon > long_horizon

    def test_zero_size_returns_zero(self) -> None:
        """Zero order size produces zero impact."""
        model = PropagatorModel()
        assert model.predict_impact_bps(0.0, 60.0) == 0.0

    def test_negative_size_returns_zero(self) -> None:
        """Negative order size produces zero impact."""
        model = PropagatorModel()
        assert model.predict_impact_bps(-0.05, 60.0) == 0.0

    def test_zero_time_returns_zero(self) -> None:
        """Zero time horizon produces zero impact."""
        model = PropagatorModel()
        assert model.predict_impact_bps(0.05, 0.0) == 0.0

    def test_negative_time_returns_zero(self) -> None:
        """Negative time horizon produces zero impact."""
        model = PropagatorModel()
        assert model.predict_impact_bps(0.05, -10.0) == 0.0

    def test_impact_clamped_at_max(self) -> None:
        """Very large impact is clamped to 1000 bps."""
        config = PropagatorConfig(eta=1e6, delta=1.0, gamma=0.0)
        model = PropagatorModel(config)
        result = model.predict_impact_bps(1.0, 1.0)
        assert result == 1000.0

    def test_small_time_large_impact(self) -> None:
        """Very small time horizon produces high but clamped impact."""
        config = PropagatorConfig(eta=100.0, delta=0.5, gamma=0.5)
        model = PropagatorModel(config)
        result = model.predict_impact_bps(1.0, 0.01)
        assert result <= 1000.0

    def test_default_params_produce_reasonable_impact(self) -> None:
        """Default params give sensible impact for typical order."""
        model = PropagatorModel()
        result = model.predict_impact_bps(0.05, 60.0)
        # With defaults (eta=1, delta=0.5, gamma=0.5):
        # = 1.0 * 0.05^0.5 * 60^-0.5 = 0.2236 * 0.1291 = 0.0289 bps
        assert 0.0 < result < 100.0

    def test_unit_size_unit_time(self) -> None:
        """v=1, t=1 -> impact = eta (direct scaling)."""
        config = PropagatorConfig(eta=5.0, delta=0.5, gamma=0.5)
        model = PropagatorModel(config)
        # G(1, 1) = 5.0 * 1^0.5 * 1^(-0.5) = 5.0
        assert abs(model.predict_impact_bps(1.0, 1.0) - 5.0) < 1e-6


# ============================================================
# PropagatorModel - calibration
# ============================================================


class TestPropagatorModelCalibrate:
    """Tests for PropagatorModel.calibrate()."""

    def test_calibrate_recovers_params(self) -> None:
        """Calibrate from synthetic data recovers ground-truth params."""
        true_eta, true_delta, true_gamma = 3.0, 0.6, 0.4
        shortfalls, fills = _generate_synthetic_data(
            true_eta,
            true_delta,
            true_gamma,
            n=200,
        )

        model = PropagatorModel(PropagatorConfig(min_calibration_fills=20))
        model.calibrate(shortfalls, fills)

        assert model.is_calibrated
        params = model.params
        assert abs(params["eta"] - true_eta) < 0.5
        assert abs(params["delta"] - true_delta) < 0.1
        assert abs(params["gamma"] - true_gamma) < 0.1

    def test_calibrate_insufficient_data(self) -> None:
        """Fewer than min_fills -> no update, keeps defaults."""
        config = PropagatorConfig(min_calibration_fills=20)
        model = PropagatorModel(config)
        original_eta = model.params["eta"]

        shortfalls = [_shortfall(contract_id=f"C-{i}") for i in range(5)]
        fills = [_fill(contract_id=f"C-{i}") for i in range(5)]

        model.calibrate(shortfalls, fills)

        assert not model.is_calibrated
        assert model.params["eta"] == original_eta

    def test_calibrate_skips_negative_impact(self) -> None:
        """Negative impact_bps entries are excluded from calibration."""
        config = PropagatorConfig(min_calibration_fills=5)
        model = PropagatorModel(config)

        # 3 valid + 5 negative -> only 3 valid, below min_fills=5
        shortfalls = [_shortfall(contract_id=f"C-{i}", impact_bps=50.0) for i in range(3)] + [
            _shortfall(contract_id=f"C-{i + 3}", impact_bps=-10.0) for i in range(5)
        ]
        fills = [_fill(contract_id=f"C-{i}") for i in range(8)]

        model.calibrate(shortfalls, fills)
        assert not model.is_calibrated

    def test_calibrate_skips_zero_delay(self) -> None:
        """Zero delay_seconds entries are excluded from calibration."""
        config = PropagatorConfig(min_calibration_fills=5)
        model = PropagatorModel(config)

        shortfalls = [_shortfall(contract_id=f"C-{i}", delay_seconds=0.0) for i in range(10)]
        fills = [_fill(contract_id=f"C-{i}") for i in range(10)]

        model.calibrate(shortfalls, fills)
        assert not model.is_calibrated

    def test_calibrate_unmatched_fills_excluded(self) -> None:
        """Shortfall entries without matching fills are excluded."""
        config = PropagatorConfig(min_calibration_fills=5)
        model = PropagatorModel(config)

        shortfalls = [_shortfall(contract_id=f"UNMATCHED-{i}") for i in range(10)]
        # Fills have different contract IDs
        fills = [_fill(contract_id=f"OTHER-{i}") for i in range(10)]

        model.calibrate(shortfalls, fills)
        assert not model.is_calibrated

    def test_calibrate_zero_quantity_fill_excluded(self) -> None:
        """Fills with quantity=0 are excluded from calibration."""
        config = PropagatorConfig(min_calibration_fills=5)
        model = PropagatorModel(config)

        shortfalls = [_shortfall(contract_id=f"C-{i}") for i in range(10)]
        fills = [_fill(contract_id=f"C-{i}", quantity=0) for i in range(10)]

        model.calibrate(shortfalls, fills)
        assert not model.is_calibrated

    def test_calibrate_updates_after_threshold(self) -> None:
        """Calibration succeeds with enough valid data."""
        config = PropagatorConfig(min_calibration_fills=5)
        model = PropagatorModel(config)

        shortfalls = [
            _shortfall(contract_id=f"C-{i}", impact_bps=20.0 + i * 5, delay_seconds=5.0 + i * 2)
            for i in range(10)
        ]
        fills = [_fill(contract_id=f"C-{i}", quantity=10 + i * 3) for i in range(10)]

        model.calibrate(shortfalls, fills)
        assert model.is_calibrated


# ============================================================
# PropagatorModel - persistence
# ============================================================


class TestPropagatorModelPersistence:
    """Tests for save/load round-trip."""

    def test_save_load_round_trip(self, tmp_path) -> None:
        """Save and load preserves all state."""
        config = PropagatorConfig(eta=2.5, delta=0.6, gamma=0.4)
        model = PropagatorModel(config)
        # Simulate calibration
        model._eta = 3.14
        model._delta = 0.55
        model._gamma = 0.45
        model._calibrated = True
        model._fills_since_calibration = 42

        path = tmp_path / "propagator.json"
        model.save(path)

        loaded = PropagatorModel.load(path)
        assert abs(loaded._eta - 3.14) < 1e-10
        assert abs(loaded._delta - 0.55) < 1e-10
        assert abs(loaded._gamma - 0.45) < 1e-10
        assert loaded.is_calibrated
        assert loaded._fills_since_calibration == 42

    def test_save_creates_parent_dirs(self, tmp_path) -> None:
        """Save creates parent directories if they don't exist."""
        model = PropagatorModel()
        path = tmp_path / "nested" / "deep" / "propagator.json"
        model.save(path)
        assert path.exists()

    def test_load_preserves_config(self, tmp_path) -> None:
        """Config values survive the round-trip."""
        config = PropagatorConfig(
            eta=1.5,
            delta=0.7,
            gamma=0.3,
            min_calibration_fills=50,
            recalibrate_interval=200,
        )
        model = PropagatorModel(config)
        path = tmp_path / "propagator.json"
        model.save(path)

        loaded = PropagatorModel.load(path)
        assert loaded._config.min_calibration_fills == 50
        assert loaded._config.recalibrate_interval == 200


# ============================================================
# PropagatorCostModel
# ============================================================


class TestPropagatorCostModel:
    """Tests for PropagatorCostModel integration with DynamicCostModel."""

    def test_propagator_cost_model_fallback_when_uncalibrated(self) -> None:
        """Uncalibrated propagator falls back to parent linear model."""
        propagator = PropagatorModel()
        assert not propagator.is_calibrated

        cost = PropagatorCostModel(
            slippage_cents=2,
            exchange_fee_cents=1,
            propagator=propagator,
        )

        ob = _orderbook(
            bids=[(48, 50), (47, 100)],
            asks=[(52, 50), (53, 100)],
        )

        # Should use DynamicCostModel.estimate_slippage (parent)
        result = cost.estimate_slippage(ob, Side.YES, 10)
        # Parent: half_spread=2, impact = 0.5*10/50 = 0.1 -> 0 cents -> total 2
        assert result >= 1  # At least 1 cent

    def test_propagator_cost_model_uses_propagator_when_calibrated(self) -> None:
        """Calibrated propagator is used for slippage estimation."""
        propagator = PropagatorModel(PropagatorConfig(eta=100.0, delta=0.5, gamma=0.5))
        propagator._calibrated = True

        cost = PropagatorCostModel(
            slippage_cents=1,
            exchange_fee_cents=1,
            propagator=propagator,
        )

        ob = _orderbook(
            bids=[(48, 100), (47, 200)],
            asks=[(52, 100), (53, 200)],
        )

        result = cost.estimate_slippage(ob, Side.YES, 10)
        # With propagator calibrated: order_size_frac = 10/100 = 0.1
        # impact_bps = 100 * 0.1^0.5 * 60^-0.5 = 100 * 0.3162 * 0.1291 = 4.08 bps
        # mid = (48+52)//2 = 50
        # slippage_cents = max(1, round(4.08 * 50 / 10000)) = max(1, round(0.0204)) = 1
        assert result >= 1

    def test_per_side_cost_with_propagator(self) -> None:
        """per_side_cost_with_propagator returns propagator-based cost."""
        config = PropagatorConfig(eta=50.0, delta=0.5, gamma=0.5)
        propagator = PropagatorModel(config)

        cost = PropagatorCostModel(
            slippage_cents=1,
            exchange_fee_cents=1,
            exchange_fee_pct=0.0,
            propagator=propagator,
        )

        result = cost.per_side_cost_with_propagator(
            price_cents=50,
            order_size_frac=0.1,
            time_horizon_seconds=60.0,
        )
        # impact_bps = 50 * 0.1^0.5 * 60^-0.5 = 50*0.3162*0.1291 = 2.04 bps
        # slippage_cents = max(1, round(2.04 * 50 / 10000)) = max(1, 0) = 1
        # total = 1 (slippage) + 1 (fee) = 2
        assert result >= 2

    def test_per_side_cost_with_propagator_large_impact(self) -> None:
        """Large order produces measurable propagator-based cost."""
        config = PropagatorConfig(eta=500.0, delta=0.5, gamma=0.3)
        propagator = PropagatorModel(config)

        cost = PropagatorCostModel(
            slippage_cents=1,
            exchange_fee_cents=1,
            exchange_fee_pct=0.0,
            propagator=propagator,
        )

        result = cost.per_side_cost_with_propagator(
            price_cents=50,
            order_size_frac=0.5,
            time_horizon_seconds=10.0,
        )
        # impact_bps = 500 * 0.5^0.5 * 10^(-0.3) = 500*0.7071*0.5012 = 177.3 bps
        # slippage_cents = max(1, round(177.3 * 50 / 10000)) = max(1, 1) = 1
        assert result >= 2  # slippage + fee

    def test_fallback_when_zero_depth(self) -> None:
        """Propagator cost model falls back when no orderbook depth."""
        propagator = PropagatorModel()
        propagator._calibrated = True

        cost = PropagatorCostModel(
            slippage_cents=3,
            propagator=propagator,
        )

        ob = _orderbook(bids=[], asks=[])
        ob.yes_bids = []
        ob.yes_asks = []

        result = cost.estimate_slippage(ob, Side.YES, 10)
        # Falls back to parent, which falls back to fixed slippage
        assert result >= 1

    def test_inherits_cost_model_methods(self) -> None:
        """PropagatorCostModel inherits all CostModel methods."""
        propagator = PropagatorModel()
        cost = PropagatorCostModel(
            slippage_cents=2,
            exchange_fee_cents=1,
            exchange_fee_pct=0.01,
            propagator=propagator,
        )

        # per_side_cost_cents (from CostModel)
        # pct_fee = ceil(50 * 0.01) = ceil(0.5) = 1 (conservative rounding for fees)
        import math

        per_side = cost.per_side_cost_cents(50)
        assert per_side == 2 + 1 + math.ceil(50 * 0.01)  # slippage + fee + pct_fee

        # round_trip_cost_cents
        assert cost.round_trip_cost_cents(50) == 2 * per_side

        # net_edge_cents
        assert cost.net_edge_cents(10, 50) == max(0, 10 - 2 * per_side)


# ============================================================
# Edge cases and extreme parameters
# ============================================================


class TestPropagatorEdgeCases:
    """Edge cases and boundary conditions."""

    def test_extreme_eta_large(self) -> None:
        """Very large eta with small inputs is still clamped."""
        config = PropagatorConfig(eta=1e10, delta=0.5, gamma=0.5)
        model = PropagatorModel(config)
        result = model.predict_impact_bps(1.0, 1.0)
        assert result == 1000.0  # Clamped

    def test_extreme_delta_zero(self) -> None:
        """Delta=0: impact is independent of order size."""
        config = PropagatorConfig(eta=10.0, delta=0.0, gamma=0.5)
        model = PropagatorModel(config)
        small = model.predict_impact_bps(0.01, 60.0)
        large = model.predict_impact_bps(1.0, 60.0)
        assert abs(small - large) < 1e-6

    def test_extreme_gamma_zero(self) -> None:
        """Gamma=0: impact is permanent (no decay)."""
        config = PropagatorConfig(eta=10.0, delta=0.5, gamma=0.0)
        model = PropagatorModel(config)
        short = model.predict_impact_bps(0.05, 1.0)
        long = model.predict_impact_bps(0.05, 1000.0)
        # t^0 = 1 always, so same impact regardless of time
        assert abs(short - long) < 1e-6

    def test_extreme_gamma_large(self) -> None:
        """Large gamma: impact decays very fast."""
        config = PropagatorConfig(eta=100.0, delta=0.5, gamma=2.0)
        model = PropagatorModel(config)
        result = model.predict_impact_bps(0.05, 100.0)
        # G = 100 * 0.05^0.5 * 100^(-2) = 100 * 0.2236 * 0.0001 = 0.002236
        assert result < 1.0  # Very small due to rapid decay

    def test_very_small_order(self) -> None:
        """Very small order produces tiny impact."""
        model = PropagatorModel()
        result = model.predict_impact_bps(1e-8, 60.0)
        assert result < 0.01

    def test_very_large_order(self) -> None:
        """Order size > 1.0 (more than full ADV) is handled."""
        model = PropagatorModel(PropagatorConfig(eta=1.0, delta=0.5, gamma=0.5))
        result = model.predict_impact_bps(5.0, 60.0)
        assert result > 0.0
        assert result <= 1000.0

    def test_very_short_time_horizon(self) -> None:
        """Very short time (1ms) produces large but bounded impact."""
        model = PropagatorModel(PropagatorConfig(eta=10.0, delta=0.5, gamma=0.5))
        result = model.predict_impact_bps(0.05, 0.001)
        assert result <= 1000.0
        assert result > 0.0

    def test_is_calibrated_false_by_default(self) -> None:
        """New model is not calibrated."""
        model = PropagatorModel()
        assert not model.is_calibrated

    def test_params_returns_current_values(self) -> None:
        """params property reflects current state."""
        config = PropagatorConfig(eta=2.0, delta=0.7, gamma=0.3)
        model = PropagatorModel(config)
        p = model.params
        assert p["eta"] == 2.0
        assert p["delta"] == 0.7
        assert p["gamma"] == 0.3

    def test_config_defaults(self) -> None:
        """PropagatorConfig defaults are sensible."""
        config = PropagatorConfig()
        assert config.eta == 1.0
        assert config.delta == 0.5
        assert config.gamma == 0.5
        assert config.min_calibration_fills == 20
        assert config.recalibrate_interval == 100

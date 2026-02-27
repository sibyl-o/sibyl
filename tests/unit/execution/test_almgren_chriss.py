"""Tests for Almgren-Chriss optimal execution scheduler."""

from __future__ import annotations

import json

import pytest

from sibyl.execution.almgren_chriss import (
    AlmgrenChrissConfig,
    AlmgrenChrissScheduler,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def default_scheduler() -> AlmgrenChrissScheduler:
    return AlmgrenChrissScheduler()


@pytest.fixture()
def high_risk_scheduler() -> AlmgrenChrissScheduler:
    """High risk aversion -> front-loaded schedule."""
    return AlmgrenChrissScheduler(
        AlmgrenChrissConfig(risk_aversion=1.0, volatility=0.5),
    )


@pytest.fixture()
def risk_neutral_scheduler() -> AlmgrenChrissScheduler:
    """Near-zero risk aversion -> TWAP."""
    return AlmgrenChrissScheduler(
        AlmgrenChrissConfig(risk_aversion=1e-30, volatility=0.02),
    )


# ---------------------------------------------------------------------------
# Schedule: basic properties
# ---------------------------------------------------------------------------


class TestScheduleBasicProperties:
    """Verify fundamental invariants of the schedule."""

    def test_schedule_sums_to_total(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=10)
        total = sum(s.quantity for s in slices)
        assert total == 100.0

    def test_schedule_sums_to_total_large(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(1000, n_steps=20)
        total = sum(s.quantity for s in slices)
        assert total == 1000.0

    def test_cumulative_monotonically_increasing(
        self, default_scheduler: AlmgrenChrissScheduler,
    ) -> None:
        slices = default_scheduler.schedule(100, n_steps=10)
        for i in range(1, len(slices)):
            assert slices[i].cumulative >= slices[i - 1].cumulative

    def test_remaining_monotonically_decreasing(
        self, default_scheduler: AlmgrenChrissScheduler,
    ) -> None:
        slices = default_scheduler.schedule(100, n_steps=10)
        for i in range(1, len(slices)):
            assert slices[i].remaining <= slices[i - 1].remaining

    def test_last_remaining_is_zero(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=10)
        assert slices[-1].remaining == 0.0

    def test_last_cumulative_equals_total(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=10)
        assert slices[-1].cumulative == 100.0

    def test_all_quantities_non_negative(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        """For positive Q, all trade quantities should be non-negative."""
        slices = default_scheduler.schedule(100, n_steps=10)
        for s in slices:
            assert s.quantity >= 0

    def test_step_indices_sequential(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=5)
        for i, s in enumerate(slices):
            assert s.step == i

    def test_time_fraction_correct(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=5)
        for s in slices:
            expected = (s.step + 1) / 5
            assert abs(s.time_fraction - expected) < 1e-10

    def test_final_time_fraction_is_one(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=10)
        assert abs(slices[-1].time_fraction - 1.0) < 1e-10

    def test_n_slices_matches_n_steps(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(100, n_steps=7)
        assert len(slices) == 7


# ---------------------------------------------------------------------------
# Schedule: special cases
# ---------------------------------------------------------------------------


class TestScheduleSpecialCases:
    """Edge cases: Q=0, Q=1, N=1."""

    def test_zero_quantity_empty_schedule(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(0)
        assert slices == []

    def test_single_step_all_at_once(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        slices = default_scheduler.schedule(50, n_steps=1)
        assert len(slices) == 1
        assert slices[0].quantity == 50.0
        assert slices[0].remaining == 0.0
        assert slices[0].cumulative == 50.0
        assert slices[0].time_fraction == 1.0

    def test_quantity_one(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        """Q=1 should still produce a valid schedule summing to 1."""
        slices = default_scheduler.schedule(1, n_steps=5)
        total = sum(s.quantity for s in slices)
        assert total == 1.0

    def test_uses_default_n_steps(self) -> None:
        scheduler = AlmgrenChrissScheduler(AlmgrenChrissConfig(n_steps=3))
        slices = scheduler.schedule(30)
        assert len(slices) == 3
        assert sum(s.quantity for s in slices) == 30.0


# ---------------------------------------------------------------------------
# Schedule: risk aversion effects
# ---------------------------------------------------------------------------


class TestRiskAversionEffects:
    """Verify that risk aversion controls schedule shape."""

    def test_high_risk_aversion_front_loaded(
        self, high_risk_scheduler: AlmgrenChrissScheduler,
    ) -> None:
        """High risk aversion should front-load trades (first slice > last slice)."""
        slices = high_risk_scheduler.schedule(100, n_steps=10)
        assert slices[0].quantity > slices[-1].quantity

    def test_risk_neutral_approx_twap(self, risk_neutral_scheduler: AlmgrenChrissScheduler) -> None:
        """Near-zero risk aversion should produce approximately equal splits."""
        slices = risk_neutral_scheduler.schedule(100, n_steps=10)
        quantities = [s.quantity for s in slices]
        mean_qty = sum(quantities) / len(quantities)
        for q in quantities:
            assert abs(q - mean_qty) < 2.0, (
                f"TWAP deviation too large: {q} vs mean {mean_qty}"
            )

    def test_higher_risk_aversion_more_front_loaded(self) -> None:
        """Compare two schedules: higher lambda -> more in first step."""
        low = AlmgrenChrissScheduler(AlmgrenChrissConfig(risk_aversion=1e-3, volatility=0.1))
        high = AlmgrenChrissScheduler(AlmgrenChrissConfig(risk_aversion=1.0, volatility=0.1))
        slices_low = low.schedule(100, n_steps=10)
        slices_high = high.schedule(100, n_steps=10)
        assert slices_high[0].quantity > slices_low[0].quantity


# ---------------------------------------------------------------------------
# Schedule: integer rounding
# ---------------------------------------------------------------------------


class TestIntegerRounding:
    """Verify integer rounding preserves total quantity."""

    def test_rounding_preserves_total_odd(self) -> None:
        scheduler = AlmgrenChrissScheduler()
        slices = scheduler.schedule(97, n_steps=10)
        assert sum(s.quantity for s in slices) == 97.0

    def test_rounding_preserves_total_prime(self) -> None:
        scheduler = AlmgrenChrissScheduler()
        slices = scheduler.schedule(37, n_steps=7)
        assert sum(s.quantity for s in slices) == 37.0

    def test_rounding_preserves_total_small_q(self) -> None:
        scheduler = AlmgrenChrissScheduler()
        slices = scheduler.schedule(3, n_steps=10)
        assert sum(s.quantity for s in slices) == 3.0


# ---------------------------------------------------------------------------
# Cost metrics
# ---------------------------------------------------------------------------


class TestExpectedCost:
    """Verify expected cost computation."""

    def test_positive_for_nonzero_q(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        assert default_scheduler.expected_cost(100) > 0

    def test_zero_for_zero_q(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        assert default_scheduler.expected_cost(0) == 0.0

    def test_increases_with_quantity(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        cost_50 = default_scheduler.expected_cost(50)
        cost_100 = default_scheduler.expected_cost(100)
        assert cost_100 > cost_50

    def test_increases_with_impact(self) -> None:
        low = AlmgrenChrissScheduler(
            AlmgrenChrissConfig(temporary_impact=0.001, permanent_impact=0.0001),
        )
        high = AlmgrenChrissScheduler(
            AlmgrenChrissConfig(temporary_impact=0.1, permanent_impact=0.01),
        )
        assert high.expected_cost(100) > low.expected_cost(100)


class TestCostVariance:
    """Verify cost variance computation."""

    def test_positive_for_nonzero_q(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        assert default_scheduler.cost_variance(100) > 0

    def test_zero_for_zero_q(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        assert default_scheduler.cost_variance(0) == 0.0

    def test_increases_with_volatility(self) -> None:
        low_vol = AlmgrenChrissScheduler(AlmgrenChrissConfig(volatility=0.01))
        high_vol = AlmgrenChrissScheduler(AlmgrenChrissConfig(volatility=0.10))
        assert high_vol.cost_variance(100) > low_vol.cost_variance(100)


class TestObjective:
    """Verify objective = E[cost] + lambda * Var[cost]."""

    def test_objective_decomposition(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        Q = 100
        ec = default_scheduler.expected_cost(Q)
        cv = default_scheduler.cost_variance(Q)
        lam = default_scheduler._config.risk_aversion
        obj = default_scheduler.objective(Q)
        assert abs(obj - (ec + lam * cv)) < 1e-10

    def test_objective_zero_for_zero_q(self, default_scheduler: AlmgrenChrissScheduler) -> None:
        assert default_scheduler.objective(0) == 0.0


# ---------------------------------------------------------------------------
# Special cases: zero volatility
# ---------------------------------------------------------------------------


class TestZeroVolatility:
    """Zero volatility → risk term vanishes, effectively TWAP."""

    def test_zero_vol_schedule_sums(self) -> None:
        scheduler = AlmgrenChrissScheduler(
            AlmgrenChrissConfig(volatility=0.0, risk_aversion=1.0),
        )
        slices = scheduler.schedule(100, n_steps=10)
        assert sum(s.quantity for s in slices) == 100.0

    def test_zero_vol_approx_twap(self) -> None:
        scheduler = AlmgrenChrissScheduler(
            AlmgrenChrissConfig(volatility=0.0, risk_aversion=1.0),
        )
        slices = scheduler.schedule(100, n_steps=10)
        quantities = [s.quantity for s in slices]
        mean_qty = sum(quantities) / len(quantities)
        for q in quantities:
            assert abs(q - mean_qty) < 2.0

    def test_zero_vol_variance_is_zero(self) -> None:
        scheduler = AlmgrenChrissScheduler(
            AlmgrenChrissConfig(volatility=0.0),
        )
        assert scheduler.cost_variance(100) == 0.0


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestPersistence:
    """Save / load roundtrip."""

    def test_save_load_roundtrip(self, tmp_path) -> None:
        config = AlmgrenChrissConfig(
            risk_aversion=0.005,
            temporary_impact=0.02,
            permanent_impact=0.003,
            volatility=0.04,
            n_steps=15,
        )
        scheduler = AlmgrenChrissScheduler(config)
        path = tmp_path / "ac.json"
        scheduler.save(path)

        loaded = AlmgrenChrissScheduler.load(path)
        assert loaded._config.risk_aversion == 0.005
        assert loaded._config.temporary_impact == 0.02
        assert loaded._config.permanent_impact == 0.003
        assert loaded._config.volatility == 0.04
        assert loaded._config.n_steps == 15

    def test_config_preserved_after_load(self, tmp_path) -> None:
        """Loaded scheduler produces identical schedule to original."""
        config = AlmgrenChrissConfig(risk_aversion=1e-4, n_steps=5)
        scheduler = AlmgrenChrissScheduler(config)
        orig = scheduler.schedule(50)

        path = tmp_path / "ac2.json"
        scheduler.save(path)
        loaded = AlmgrenChrissScheduler.load(path)
        reloaded = loaded.schedule(50)

        for a, b in zip(orig, reloaded):
            assert a.step == b.step
            assert a.quantity == b.quantity
            assert abs(a.time_fraction - b.time_fraction) < 1e-10

    def test_save_creates_parent_dirs(self, tmp_path) -> None:
        scheduler = AlmgrenChrissScheduler()
        path = tmp_path / "sub" / "dir" / "ac.json"
        scheduler.save(path)
        assert path.exists()

    def test_saved_json_is_valid(self, tmp_path) -> None:
        scheduler = AlmgrenChrissScheduler()
        path = tmp_path / "ac.json"
        scheduler.save(path)
        data = json.loads(path.read_text())
        assert "config" in data
        assert data["config"]["risk_aversion"] == 1e-6

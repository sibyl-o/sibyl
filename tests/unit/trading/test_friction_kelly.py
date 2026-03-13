"""Tests for friction-aware Kelly damper."""

from __future__ import annotations

import pytest

from sibyl.trading.friction_kelly import (
    FrictionDampResult,
    FrictionKellyConfig,
    FrictionKellyDamper,
)


@pytest.fixture
def damper() -> FrictionKellyDamper:
    return FrictionKellyDamper()


@pytest.fixture
def full_friction_damper() -> FrictionKellyDamper:
    return FrictionKellyDamper(FrictionKellyConfig(impact_enabled=True))


class TestFrictionKellyConfig:
    def test_defaults(self):
        cfg = FrictionKellyConfig()
        assert cfg.spread_enabled is True
        assert cfg.fill_enabled is True
        assert cfg.cost_enabled is True
        assert cfg.impact_enabled is False
        assert cfg.min_composite_damper == 0.05

    def test_frozen(self):
        cfg = FrictionKellyConfig()
        with pytest.raises(AttributeError):
            cfg.spread_base_cents = 5.0  # type: ignore[misc]


class TestNoFriction:
    def test_no_friction_args(self, damper):
        result = damper.damp(0.15)
        assert result.damped_kelly == pytest.approx(0.15)
        assert result.composite_damper == pytest.approx(1.0)
        assert result.reason == "no friction"

    def test_low_spread_no_damping(self, damper):
        result = damper.damp(0.15, spread_cents=1.0)
        assert result.spread_damper == 1.0
        assert result.damped_kelly == pytest.approx(0.15)

    def test_high_fill_no_damping(self, damper):
        result = damper.damp(0.15, fill_probability=0.98)
        assert result.fill_damper == 1.0

    def test_low_cost_no_damping(self, damper):
        result = damper.damp(0.15, cost_cents=1.0)
        assert result.cost_damper == 1.0


class TestSpreadDamping:
    def test_moderate_spread(self, damper):
        result = damper.damp(0.20, spread_cents=5.0)
        assert 0.0 < result.spread_damper < 1.0
        assert result.damped_kelly < 0.20

    def test_heavy_spread(self, damper):
        result = damper.damp(0.20, spread_cents=10.0)
        assert result.spread_damper == pytest.approx(0.20, abs=0.01)

    def test_spread_at_base(self, damper):
        result = damper.damp(0.20, spread_cents=2.0)
        assert result.spread_damper == 1.0

    def test_spread_monotonic(self, damper):
        results = [damper.damp(0.20, spread_cents=c) for c in [2, 4, 6, 8]]
        dampers = [r.spread_damper for r in results]
        for i in range(len(dampers) - 1):
            assert dampers[i] >= dampers[i + 1]


class TestFillDamping:
    def test_low_fill_probability(self, damper):
        result = damper.damp(0.20, fill_probability=0.50)
        assert result.fill_damper < 1.0
        assert result.damped_kelly < 0.20

    def test_zero_fill_probability(self, damper):
        result = damper.damp(0.20, fill_probability=0.0)
        assert result.fill_damper == pytest.approx(0.30, abs=0.01)

    def test_fill_at_certainty(self, damper):
        result = damper.damp(0.20, fill_probability=0.95)
        assert result.fill_damper == 1.0


class TestCostDamping:
    def test_moderate_cost(self, damper):
        result = damper.damp(0.20, cost_cents=5.0)
        assert 0.0 < result.cost_damper < 1.0

    def test_heavy_cost(self, damper):
        result = damper.damp(0.20, cost_cents=10.0)
        assert result.cost_damper == pytest.approx(0.30, abs=0.01)

    def test_cost_at_base(self, damper):
        result = damper.damp(0.20, cost_cents=2.0)
        assert result.cost_damper == 1.0


class TestImpactDamping:
    def test_impact_disabled_by_default(self, damper):
        result = damper.damp(0.20, impact_bps=50.0)
        assert result.impact_damper == 1.0

    def test_impact_enabled(self, full_friction_damper):
        result = full_friction_damper.damp(0.20, impact_bps=15.0)
        assert result.impact_damper < 1.0

    def test_impact_low(self, full_friction_damper):
        result = full_friction_damper.damp(0.20, impact_bps=3.0)
        assert result.impact_damper == 1.0

    def test_impact_heavy(self, full_friction_damper):
        result = full_friction_damper.damp(0.20, impact_bps=30.0)
        assert result.impact_damper == pytest.approx(0.20, abs=0.01)


class TestCompositeDamping:
    def test_multiple_frictions_compound(self, damper):
        result = damper.damp(0.20, spread_cents=6.0, fill_probability=0.70, cost_cents=5.0)
        assert result.composite_damper < result.spread_damper
        assert result.damped_kelly < 0.20

    def test_min_composite_floor(self):
        cfg = FrictionKellyConfig(min_composite_damper=0.10)
        damper = FrictionKellyDamper(cfg)
        result = damper.damp(0.20, spread_cents=20.0, fill_probability=0.01, cost_cents=20.0)
        assert result.composite_damper >= 0.10

    def test_reason_string(self, damper):
        result = damper.damp(0.20, spread_cents=5.0, cost_cents=5.0)
        assert "spread" in result.reason
        assert "cost" in result.reason


class TestEdgeCases:
    def test_zero_raw_kelly(self, damper):
        result = damper.damp(0.0, spread_cents=5.0)
        assert result.damped_kelly == 0.0

    def test_negative_raw_kelly(self, damper):
        result = damper.damp(-0.05, spread_cents=5.0)
        assert result.damped_kelly < 0

    def test_all_disabled(self):
        cfg = FrictionKellyConfig(
            spread_enabled=False, fill_enabled=False,
            cost_enabled=False, impact_enabled=False,
        )
        damper = FrictionKellyDamper(cfg)
        result = damper.damp(0.20, spread_cents=20.0, fill_probability=0.01)
        assert result.damped_kelly == pytest.approx(0.20)

    def test_result_dataclass_fields(self, damper):
        result = damper.damp(0.15)
        assert hasattr(result, "raw_kelly")
        assert hasattr(result, "damped_kelly")
        assert hasattr(result, "composite_damper")
        assert hasattr(result, "reason")

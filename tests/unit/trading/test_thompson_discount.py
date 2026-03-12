"""Tests for Thompson sampling discount factor (non-stationarity)."""

from __future__ import annotations

import json
import tempfile

import pytest

from sibyl.trading.thompson_selector import StrategyArm, ThompsonStrategySelector


class TestThompsonDiscount:
    """Discounted Thompson sampling for non-stationary environments."""

    def test_gamma_one_backward_compatible(self):
        """gamma=1.0 should reproduce exact old behavior."""
        arm = StrategyArm(name="test", gamma=1.0)
        arm.update(reward=True)
        assert arm.alpha == 2.0
        assert arm.beta == 1.0
        arm.update(reward=False)
        assert arm.alpha == 2.0
        assert arm.beta == 2.0
        arm.update(reward=True)
        assert arm.alpha == 3.0
        assert arm.beta == 2.0

    def test_discount_decay_math(self):
        """gamma < 1 should decay old observations geometrically."""
        arm = StrategyArm(name="test", alpha=1.0, beta=1.0, gamma=0.5)
        # First update: alpha = 0.5*1 + 1 = 1.5, beta = 0.5*1 + 0 = 0.5
        arm.update(reward=True)
        assert arm.alpha == pytest.approx(1.5)
        assert arm.beta == pytest.approx(0.5)

        # Second update (loss): alpha = 0.5*1.5 + 0 = 0.75, beta = 0.5*0.5 + 1 = 1.25
        arm.update(reward=False)
        assert arm.alpha == pytest.approx(0.75)
        assert arm.beta == pytest.approx(1.25)

    def test_serialization_roundtrip(self):
        """gamma should survive save/load cycle."""
        arm = StrategyArm(name="test", alpha=2.0, beta=3.0, gamma=0.95)
        d = arm.to_dict()
        assert d["gamma"] == 0.95
        restored = StrategyArm.from_dict(d)
        assert restored.gamma == 0.95
        assert restored.alpha == 2.0
        assert restored.beta == 3.0

    def test_from_dict_default_gamma(self):
        """Old serialized files without gamma should default to 1.0."""
        d = {"name": "old_arm", "alpha": 5.0, "beta": 3.0, "total_trades": 6, "total_wins": 4}
        arm = StrategyArm.from_dict(d)
        assert arm.gamma == 1.0

    def test_selector_passes_gamma_to_arms(self):
        """ThompsonStrategySelector should pass gamma to new arms."""
        selector = ThompsonStrategySelector(
            strategy_names=["a", "b"],
            gamma=0.99,
        )
        for arm in selector.arms.values():
            assert arm.gamma == 0.99

    def test_selector_save_load_with_gamma(self):
        """Full selector save/load preserves gamma per arm."""
        selector = ThompsonStrategySelector(
            strategy_names=["a", "b"],
            gamma=0.98,
            seed=42,
        )
        selector.update("a", reward=True)
        selector.update("b", reward=False)

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as f:
            selector.save(f.name)
            loaded = ThompsonStrategySelector.load(f.name, seed=42)

        assert loaded.arms["a"].gamma == 0.98
        assert loaded.arms["b"].gamma == 0.98
        assert loaded.arms["a"].alpha == pytest.approx(selector.arms["a"].alpha)

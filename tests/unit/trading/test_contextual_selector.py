"""Tests for ContextualStrategySelector (LinUCB + Thompson fallback)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest

from sibyl.trading.contextual_selector import (
    CONTEXT_FEATURES,
    ContextualBanditConfig,
    ContextualStrategySelector,
    LinUCBArm,
)
from sibyl.trading.thompson_selector import StrategyArm

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_context(**kwargs: float) -> dict[str, float]:
    """Convenience helper: returns a context dict with sensible defaults."""
    ctx: dict[str, float] = {
        "spread_pct": 0.05,
        "vol": 0.02,
        "time_to_expiry_hours": 24.0,
        "depth_ratio": 1.0,
        "regime_state": 1.0,
        "domain_id": 0.0,
        "recent_win_rate": 0.5,
    }
    ctx.update(kwargs)
    return ctx


@dataclass
class _FakeSettlementEvent:
    """Minimal stand-in for SettlementEvent."""

    contract_id: str
    realized_pnl_cents: int
    quantity: int = 1


# ---------------------------------------------------------------------------
# Initialization
# ---------------------------------------------------------------------------


class TestContextualSelectorInit:
    """Initialization from names, arms, and config."""

    def test_init_with_strategy_names(self):
        sel = ContextualStrategySelector(["a", "b", "c"])
        assert set(sel.strategy_names) == {"a", "b", "c"}
        # LinUCB arms should mirror Thompson arms
        assert set(sel._linucb_arms.keys()) == {"a", "b", "c"}

    def test_init_with_existing_arms(self):
        thompson_arms = [
            StrategyArm(name="x", alpha=3.0, beta=2.0),
            StrategyArm(name="y", alpha=1.0, beta=1.0),
        ]
        linucb_arms = [
            LinUCBArm.create("x", 7),
            LinUCBArm.create("y", 7),
        ]
        sel = ContextualStrategySelector(
            arms=thompson_arms,
            linucb_arms=linucb_arms,
        )
        assert sel.arms["x"].alpha == 3.0
        assert sel._linucb_arms["x"].n_updates == 0

    def test_init_creates_linucb_from_strategy_names(self):
        sel = ContextualStrategySelector(["dir", "mm"])
        for name in ("dir", "mm"):
            arm = sel._linucb_arms[name]
            # A should be identity
            np.testing.assert_array_almost_equal(arm.A, np.eye(7))
            # b should be zeros
            np.testing.assert_array_almost_equal(arm.b, np.zeros((7, 1)))

    def test_init_default_config(self):
        sel = ContextualStrategySelector(["a"])
        assert sel._config.alpha == 1.0
        assert sel._config.context_dim == 7
        assert sel._config.fallback_to_thompson is True
        assert sel._config.min_context_updates == 10

    def test_init_custom_config(self):
        cfg = ContextualBanditConfig(alpha=2.5, context_dim=7, min_context_updates=5)
        sel = ContextualStrategySelector(["a"], config=cfg)
        assert sel._config.alpha == 2.5
        assert sel._config.min_context_updates == 5


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


class TestContextualSelectorSelect:
    """LinUCB selection vs Thompson fallback."""

    def test_select_without_context_falls_back_to_thompson(self):
        sel = ContextualStrategySelector(["dir", "hybrid"], seed=42)
        name = sel.select(context=None)
        assert name in ("dir", "hybrid")

    def test_select_with_context_below_min_updates(self):
        """Insufficient LinUCB data -> Thompson fallback."""
        sel = ContextualStrategySelector(
            ["a", "b"],
            config=ContextualBanditConfig(min_context_updates=100),
            seed=42,
        )
        ctx = _make_context()
        name = sel.select(context=ctx)
        assert name in ("a", "b")

    def test_select_with_context_uses_linucb(self):
        """After enough updates, LinUCB selection should work."""
        sel = ContextualStrategySelector(
            ["strat_a", "strat_b"],
            config=ContextualBanditConfig(alpha=0.5, min_context_updates=0),
            seed=42,
        )
        ctx = _make_context(spread_pct=0.1, vol=0.01)
        # Train strat_a to be good in this context
        for _ in range(20):
            sel.update("strat_a", reward=True, context=ctx)
            sel.update("strat_b", reward=False, context=ctx)

        # LinUCB should strongly prefer strat_a here
        name = sel.select(context=ctx)
        assert name == "strat_a"

    def test_select_no_context_default_arg(self):
        """select() with no arguments defaults to Thompson."""
        sel = ContextualStrategySelector(["a"], seed=0)
        name = sel.select()
        assert name == "a"


# ---------------------------------------------------------------------------
# Update
# ---------------------------------------------------------------------------


class TestContextualSelectorUpdate:
    """update() modifies both Thompson and LinUCB state."""

    def test_update_updates_both_thompson_and_linucb(self):
        sel = ContextualStrategySelector(
            ["dir"],
            config=ContextualBanditConfig(min_context_updates=0),
        )
        ctx = _make_context()
        sel.update("dir", reward=True, context=ctx)

        # Thompson posterior updated
        assert sel.arms["dir"].alpha == 2.0
        assert sel.arms["dir"].total_trades == 1
        assert sel.arms["dir"].total_wins == 1

        # LinUCB arm updated
        assert sel._linucb_arms["dir"].n_updates == 1
        # A should no longer be identity (rank-1 update added)
        assert not np.allclose(sel._linucb_arms["dir"].A, np.eye(7))

    def test_update_without_context_only_thompson(self):
        sel = ContextualStrategySelector(["dir"])
        sel.update("dir", reward=True, context=None)

        # Thompson updated
        assert sel.arms["dir"].alpha == 2.0
        # LinUCB NOT updated
        assert sel._linucb_arms["dir"].n_updates == 0
        np.testing.assert_array_almost_equal(sel._linucb_arms["dir"].A, np.eye(7))

    def test_update_false_reward(self):
        sel = ContextualStrategySelector(["dir"])
        ctx = _make_context()
        sel.update("dir", reward=False, context=ctx)
        # Thompson: beta incremented
        assert sel.arms["dir"].beta == 2.0
        # LinUCB: b gets reward=0.0 update (only A changes)
        assert sel._linucb_arms["dir"].n_updates == 1

    def test_update_unknown_strategy_raises(self):
        sel = ContextualStrategySelector(["dir"])
        with pytest.raises(KeyError, match="Unknown strategy"):
            sel.update("nonexistent", reward=True)


# ---------------------------------------------------------------------------
# LinUCBArm
# ---------------------------------------------------------------------------


class TestLinUCBArm:
    """Per-arm LinUCB mechanics."""

    def test_linucb_arm_create(self):
        arm = LinUCBArm.create("test", d=5)
        assert arm.name == "test"
        np.testing.assert_array_almost_equal(arm.A, np.eye(5))
        np.testing.assert_array_almost_equal(arm.b, np.zeros((5, 1)))
        assert arm.n_updates == 0

    def test_linucb_arm_ucb_score(self):
        """UCB score is deterministic for given A, b, x."""
        arm = LinUCBArm.create("test", d=3)
        x = np.array([[1.0], [0.0], [0.0]])
        # With identity A and zero b: theta = 0, exploit = 0
        # explore = alpha * sqrt(x^T @ I @ x) = alpha * 1.0
        score = arm.ucb_score(x, alpha=2.0)
        assert abs(score - 2.0) < 1e-6

    def test_linucb_arm_ucb_after_update(self):
        """After updating with reward=1 on x, exploit component should be positive."""
        arm = LinUCBArm.create("test", d=3)
        x = np.array([[1.0], [0.0], [0.0]])
        arm.update(x, reward=1.0)
        # Now theta should point toward x
        score = arm.ucb_score(x, alpha=0.0)  # No exploration
        assert score > 0

    def test_linucb_arm_update(self):
        arm = LinUCBArm.create("test", d=2)
        x = np.array([[1.0], [0.5]])
        arm.update(x, reward=1.0)
        assert arm.n_updates == 1
        # A should be I + x @ x^T
        expected_A = np.eye(2) + x @ x.T
        np.testing.assert_array_almost_equal(arm.A, expected_A)
        # b should be 1.0 * x
        np.testing.assert_array_almost_equal(arm.b, x)

    def test_linucb_arm_serialization(self):
        arm = LinUCBArm.create("test", d=3)
        x = np.array([[0.5], [1.0], [0.2]])
        arm.update(x, reward=1.0)
        arm.update(x, reward=0.0)

        d = arm.to_dict()
        restored = LinUCBArm.from_dict(d)

        assert restored.name == arm.name
        assert restored.n_updates == arm.n_updates
        np.testing.assert_array_almost_equal(restored.A, arm.A)
        np.testing.assert_array_almost_equal(restored.b, arm.b)

    def test_linucb_arm_theta_property(self):
        arm = LinUCBArm.create("test", d=2)
        # With identity A and zero b: theta = 0
        np.testing.assert_array_almost_equal(arm.theta, np.zeros((2, 1)))

        x = np.array([[1.0], [0.0]])
        arm.update(x, reward=1.0)
        theta = arm.theta
        # theta = (I + x@x^T)^{-1} @ (1.0 * x)
        assert theta.shape == (2, 1)
        assert theta[0, 0] > 0  # Positive in x direction


# ---------------------------------------------------------------------------
# Context vector
# ---------------------------------------------------------------------------


class TestBuildContextVector:
    """_build_context_vector correctness."""

    def test_build_context_vector_order(self):
        sel = ContextualStrategySelector(["a"])
        ctx = {
            "spread_pct": 0.1,
            "vol": 0.2,
            "time_to_expiry_hours": 48.0,
            "depth_ratio": 1.5,
            "regime_state": 2.0,
            "domain_id": 3.0,
            "recent_win_rate": 0.7,
        }
        vec = sel._build_context_vector(ctx)
        assert vec.shape == (7, 1)
        expected = np.array([[0.1], [0.2], [48.0], [1.5], [2.0], [3.0], [0.7]])
        np.testing.assert_array_almost_equal(vec, expected)

    def test_build_context_vector_missing_keys_use_zero(self):
        sel = ContextualStrategySelector(["a"])
        ctx = {"spread_pct": 0.1}  # Only one key
        vec = sel._build_context_vector(ctx)
        assert vec.shape == (7, 1)
        assert vec[0, 0] == 0.1  # spread_pct
        assert vec[1, 0] == 0.0  # vol default

    def test_build_context_vector_defaults(self):
        """regime_state defaults to 1.0, recent_win_rate to 0.5."""
        sel = ContextualStrategySelector(["a"])
        ctx: dict[str, float] = {}
        vec = sel._build_context_vector(ctx)
        # regime_state at index 4
        assert vec[4, 0] == 1.0
        # recent_win_rate at index 6
        assert vec[6, 0] == 0.5

    def test_build_context_vector_empty_dict(self):
        sel = ContextualStrategySelector(["a"])
        vec = sel._build_context_vector({})
        assert vec.shape == (7, 1)
        # All defaults
        assert vec[0, 0] == 0.0  # spread_pct
        assert vec[4, 0] == 1.0  # regime_state
        assert vec[6, 0] == 0.5  # recent_win_rate


# ---------------------------------------------------------------------------
# add_strategy
# ---------------------------------------------------------------------------


class TestAddStrategy:
    """add_strategy creates both Thompson and LinUCB arms."""

    def test_add_strategy_creates_linucb_arm(self):
        sel = ContextualStrategySelector(["dir"])
        sel.add_strategy("hybrid", alpha=3.0, beta=2.0)
        assert "hybrid" in sel.strategy_names
        assert sel.arms["hybrid"].alpha == 3.0
        assert "hybrid" in sel._linucb_arms
        assert sel._linucb_arms["hybrid"].n_updates == 0

    def test_add_strategy_does_not_overwrite_linucb(self):
        """Adding an already-registered strategy should not reset LinUCB arm."""
        sel = ContextualStrategySelector(["dir"])
        ctx = _make_context()
        sel.update("dir", reward=True, context=ctx)
        assert sel._linucb_arms["dir"].n_updates == 1

        # Re-add "dir" -- Thompson arm gets replaced, but LinUCB should persist
        sel.add_strategy("dir", alpha=5.0)
        assert sel.arms["dir"].alpha == 5.0
        # LinUCB arm kept because of the `if name not in self._linucb_arms` guard
        assert sel._linucb_arms["dir"].n_updates == 1


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class TestContextualSelectorPersistence:
    """save/load roundtrip."""

    def test_save_load_roundtrip(self, tmp_path: Path):
        sel = ContextualStrategySelector(
            ["a", "b"],
            config=ContextualBanditConfig(alpha=2.5, min_context_updates=5),
            seed=42,
        )
        ctx = _make_context()
        for _ in range(3):
            sel.update("a", reward=True, context=ctx)
            sel.update("b", reward=False, context=ctx)

        path = tmp_path / "sel.json"
        sel.save(path)

        loaded = ContextualStrategySelector.load(path, seed=42)
        assert set(loaded.strategy_names) == {"a", "b"}
        assert loaded.arms["a"].alpha == sel.arms["a"].alpha
        assert loaded.arms["a"].beta == sel.arms["a"].beta
        assert loaded._config.alpha == 2.5
        assert loaded._config.min_context_updates == 5

    def test_save_load_preserves_linucb_state(self, tmp_path: Path):
        sel = ContextualStrategySelector(["x"], seed=0)
        ctx = _make_context(spread_pct=0.3)
        for _ in range(5):
            sel.update("x", reward=True, context=ctx)

        path = tmp_path / "state.json"
        sel.save(path)
        loaded = ContextualStrategySelector.load(path, seed=0)

        np.testing.assert_array_almost_equal(
            loaded._linucb_arms["x"].A,
            sel._linucb_arms["x"].A,
        )
        np.testing.assert_array_almost_equal(
            loaded._linucb_arms["x"].b,
            sel._linucb_arms["x"].b,
        )
        assert loaded._linucb_arms["x"].n_updates == 5

    def test_load_preserves_config(self, tmp_path: Path):
        cfg = ContextualBanditConfig(
            alpha=3.0,
            context_dim=7,
            fallback_to_thompson=False,
            min_context_updates=20,
        )
        sel = ContextualStrategySelector(["a"], config=cfg)
        path = tmp_path / "cfg_test.json"
        sel.save(path)

        loaded = ContextualStrategySelector.load(path)
        assert loaded._config.alpha == 3.0
        assert loaded._config.fallback_to_thompson is False
        assert loaded._config.min_context_updates == 20


# ---------------------------------------------------------------------------
# Settlement integration
# ---------------------------------------------------------------------------


class TestContextualSettlement:
    """on_settlement + record_trade_with_context."""

    def test_settlement_updates_linucb(self):
        sel = ContextualStrategySelector(
            ["dir"],
            config=ContextualBanditConfig(min_context_updates=0),
        )
        ctx = _make_context(vol=0.05)
        sel.record_trade_with_context("C-1", "dir", ctx)

        event = _FakeSettlementEvent(contract_id="C-1", realized_pnl_cents=50)
        sel.on_settlement(event)

        # Thompson updated (via parent)
        assert sel.arms["dir"].total_trades == 1
        # LinUCB also updated
        assert sel._linucb_arms["dir"].n_updates == 1

    def test_settlement_without_context_no_linucb_update(self):
        sel = ContextualStrategySelector(["dir"])
        sel.record_trade("C-1", "dir")  # No context stored

        event = _FakeSettlementEvent(contract_id="C-1", realized_pnl_cents=50)
        sel.on_settlement(event)

        # Thompson updated
        assert sel.arms["dir"].total_trades == 1
        # LinUCB NOT updated (no stored context)
        assert sel._linucb_arms["dir"].n_updates == 0

    def test_settlement_negative_pnl(self):
        sel = ContextualStrategySelector(
            ["dir"],
            config=ContextualBanditConfig(min_context_updates=0),
        )
        ctx = _make_context()
        sel.record_trade_with_context("C-2", "dir", ctx)

        event = _FakeSettlementEvent(contract_id="C-2", realized_pnl_cents=-30)
        sel.on_settlement(event)

        # Thompson: loss -> beta incremented
        assert sel.arms["dir"].beta == 2.0
        # LinUCB: updated with reward=0.0
        assert sel._linucb_arms["dir"].n_updates == 1

    def test_record_trade_with_context(self):
        sel = ContextualStrategySelector(["dir"])
        ctx = _make_context(spread_pct=0.08)
        sel.record_trade_with_context("C-3", "dir", ctx)

        # Contract -> strategy mapping stored (for Thompson)
        assert sel._contract_strategy["C-3"] == "dir"
        # Context stored (for LinUCB)
        assert sel._contract_context["C-3"]["spread_pct"] == 0.08

    def test_settlement_unknown_contract_is_noop(self):
        sel = ContextualStrategySelector(["dir"])
        event = _FakeSettlementEvent(contract_id="UNKNOWN", realized_pnl_cents=100)
        # Should not raise
        sel.on_settlement(event)
        assert sel.arms["dir"].total_trades == 0


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


class TestContextualSummary:
    """summary() includes LinUCB update counts."""

    def test_summary_includes_linucb_updates(self):
        sel = ContextualStrategySelector(["a", "b"])
        ctx = _make_context()
        sel.update("a", reward=True, context=ctx)
        sel.update("a", reward=True, context=ctx)
        sel.update("b", reward=False, context=ctx)

        summary = sel.summary()
        for entry in summary:
            assert "linucb_updates" in entry
        a_entry = [e for e in summary if e["name"] == "a"][0]
        b_entry = [e for e in summary if e["name"] == "b"][0]
        assert a_entry["linucb_updates"] == 2
        assert b_entry["linucb_updates"] == 1


# ---------------------------------------------------------------------------
# Config defaults
# ---------------------------------------------------------------------------


class TestContextualBanditConfig:
    """ContextualBanditConfig default values."""

    def test_config_defaults(self):
        cfg = ContextualBanditConfig()
        assert cfg.alpha == 1.0
        assert cfg.context_dim == 7
        assert cfg.fallback_to_thompson is True
        assert cfg.min_context_updates == 10


# ---------------------------------------------------------------------------
# Context features constant
# ---------------------------------------------------------------------------


class TestContextFeatures:
    """CONTEXT_FEATURES has correct entries."""

    def test_context_features_list(self):
        assert len(CONTEXT_FEATURES) == 7
        assert "spread_pct" in CONTEXT_FEATURES
        assert "vol" in CONTEXT_FEATURES
        assert "time_to_expiry_hours" in CONTEXT_FEATURES
        assert "depth_ratio" in CONTEXT_FEATURES
        assert "regime_state" in CONTEXT_FEATURES
        assert "domain_id" in CONTEXT_FEATURES
        assert "recent_win_rate" in CONTEXT_FEATURES

    def test_context_features_order(self):
        assert CONTEXT_FEATURES[0] == "spread_pct"
        assert CONTEXT_FEATURES[-1] == "recent_win_rate"


# ---------------------------------------------------------------------------
# Exploration vs Exploitation
# ---------------------------------------------------------------------------


class TestExplorationVsExploitation:
    """High alpha encourages broader exploration."""

    def test_high_alpha_explores_more(self):
        """With high alpha, selection should be more spread out."""
        # Low alpha: exploitation-heavy
        low_sel = ContextualStrategySelector(
            ["a", "b"],
            config=ContextualBanditConfig(alpha=0.01, min_context_updates=0),
            seed=42,
        )
        # High alpha: exploration-heavy
        high_sel = ContextualStrategySelector(
            ["a", "b"],
            config=ContextualBanditConfig(alpha=10.0, min_context_updates=0),
            seed=42,
        )
        ctx = _make_context()

        # Train both to prefer "a"
        for sel in (low_sel, high_sel):
            for _ in range(20):
                sel.update("a", reward=True, context=ctx)
                sel.update("b", reward=False, context=ctx)

        # Low alpha: should almost always pick "a"
        low_picks_a = sum(1 for _ in range(200) if low_sel.select(ctx) == "a")
        # High alpha: exploration term is huge, so "b" may also get selected
        high_picks_a = sum(1 for _ in range(200) if high_sel.select(ctx) == "a")

        # Low alpha should be more concentrated on "a" than high alpha
        assert low_picks_a >= high_picks_a


# ---------------------------------------------------------------------------
# LinUCB convergence
# ---------------------------------------------------------------------------


class TestLinUCBConvergence:
    """LinUCB learns context-dependent strategy preferences."""

    def test_linucb_learns_context_preference(self):
        """After enough updates, LinUCB should prefer strategy that works in given context."""
        selector = ContextualStrategySelector(
            strategy_names=["strat_a", "strat_b"],
            config=ContextualBanditConfig(alpha=0.1, min_context_updates=0),
            seed=42,
        )

        # Context where strat_a works: high spread, low vol
        ctx_a = {"spread_pct": 0.1, "vol": 0.01, "depth_ratio": 1.0, "recent_win_rate": 0.5}
        # Context where strat_b works: low spread, high vol
        ctx_b = {"spread_pct": 0.01, "vol": 0.10, "depth_ratio": 0.5, "recent_win_rate": 0.5}

        # Train: strat_a succeeds in ctx_a, strat_b succeeds in ctx_b
        for _ in range(50):
            selector.update("strat_a", reward=True, context=ctx_a)
            selector.update("strat_a", reward=False, context=ctx_b)
            selector.update("strat_b", reward=False, context=ctx_a)
            selector.update("strat_b", reward=True, context=ctx_b)

        # After training, selector should pick strat_a in ctx_a context
        picks_a = sum(1 for _ in range(100) if selector.select(ctx_a) == "strat_a")
        picks_b = sum(1 for _ in range(100) if selector.select(ctx_b) == "strat_b")

        assert picks_a > 70, f"strat_a should dominate in ctx_a but only picked {picks_a}/100 times"
        assert picks_b > 70, f"strat_b should dominate in ctx_b but only picked {picks_b}/100 times"


# ---------------------------------------------------------------------------
# Lazy import from trading package
# ---------------------------------------------------------------------------


class TestLazyImport:
    """Contextual selector available via trading.__init__ lazy import."""

    def test_import_from_trading_package(self):
        from sibyl.trading import ContextualBanditConfig, ContextualStrategySelector

        sel = ContextualStrategySelector(["a"])
        assert isinstance(sel, ContextualStrategySelector)
        cfg = ContextualBanditConfig()
        assert cfg.alpha == 1.0


# ---------------------------------------------------------------------------
# Config schema integration
# ---------------------------------------------------------------------------


class TestConfigSchemaIntegration:
    """ContextualBanditStrategyConfig in schema.py."""

    def test_strategy_configs_has_contextual_bandit(self):
        from sibyl.config.schema import StrategyConfigs

        sc = StrategyConfigs()
        assert hasattr(sc, "contextual_bandit")
        assert sc.contextual_bandit.enabled is False
        assert sc.contextual_bandit.alpha == 1.0
        assert sc.contextual_bandit.context_dim == 7
        assert sc.contextual_bandit.fallback_to_thompson is True
        assert sc.contextual_bandit.min_context_updates == 10

    def test_sibyl_config_has_contextual_bandit(self):
        from sibyl.config.schema import SibylConfig

        cfg = SibylConfig()
        assert cfg.strategies.contextual_bandit.enabled is False

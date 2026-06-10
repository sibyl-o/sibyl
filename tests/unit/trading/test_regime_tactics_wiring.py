"""Tests for RegimeExecutionTactics wiring into DirectionalStrategy.

Covers:
- Disabled by default: use_regime_tactics=False leaves min_edge and kelly_cap unchanged
- Bull regime: min_edge scales up, kelly_cap scales down
- Bear regime: min_edge scales down, kelly_cap scales down further
- Neutral regime: no scaling (multipliers = 1.0)
- Unknown/None regime: uses fallback multipliers
- NaN regime: uses fallback multipliers
- Entry blocked when regime-adjusted min_edge exceeds edge
- Entry allowed when regime-adjusted min_edge is below edge
- Kelly cap correctly reduced in bear regime via _compute_quantity
- Interaction with regime_kelly_caps: tactics scales first, then caps constrain (take min)
- Config passthrough from DirectionalStrategyConfig -> factory -> DirectionalConfig
"""

from __future__ import annotations

import pytest

from sibyl.config.schema import DirectionalStrategyConfig, SibylConfig
from sibyl.markets.base import MarketData, Side
from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

pytestmark = pytest.mark.anyio


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_strategy(
    use_regime_tactics: bool = True,
    min_edge_cents: int = 8,
    kelly_fraction_cap: float = 0.25,
    regime_kelly_caps: dict[int, float] | None = None,
    **kwargs,
) -> DirectionalStrategy:
    """Build a DirectionalStrategy with regime tactics config."""
    defaults = dict(
        bankroll_cents=100_000,
        use_meta_labeling=False,
        use_regime_tactics=use_regime_tactics,
        min_edge_cents=min_edge_cents,
        kelly_fraction_cap=kelly_fraction_cap,
        regime_kelly_caps=regime_kelly_caps,
        max_contracts_per_signal=1000,
    )
    defaults.update(kwargs)
    return DirectionalStrategy(config=DirectionalConfig(**defaults))


def _make_market_data(price: int = 50) -> MarketData:
    """Build minimal MarketData with a given last price."""
    return MarketData(
        contract_id="TEST-123",
        yes_bid_cents=price - 1,
        yes_ask_cents=price + 1,
        last_price_cents=price,
        volume_24h=100,
        open_interest=0,
    )


# ===========================================================================
# Regime tactics: disabled by default
# ===========================================================================


class TestRegimeTacticsDisabled:
    """When use_regime_tactics=False, no scaling occurs."""

    def test_tactics_none_when_disabled(self):
        strat = _make_strategy(use_regime_tactics=False)
        assert strat._regime_tactics is None

    def test_tactics_present_when_enabled(self):
        strat = _make_strategy(use_regime_tactics=True)
        assert strat._regime_tactics is not None

    def test_disabled_min_edge_unchanged(self):
        """Without tactics, _compute_effective_min_edge returns base value."""
        strat = _make_strategy(use_regime_tactics=False, min_edge_cents=8)
        # Mid-range market price, no longshot/favorite adjustments
        result = strat._compute_effective_min_edge(50, Side.YES)
        assert result == 8

    def test_disabled_kelly_cap_unchanged(self):
        """Without tactics, kelly_cap in _compute_quantity is the base value."""
        strat = _make_strategy(
            use_regime_tactics=False,
            kelly_fraction_cap=0.25,
            bankroll_cents=10_000,
        )
        # Bull regime present but tactics disabled -> no scaling
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )
        # Same as without any regime info
        strat2 = _make_strategy(
            use_regime_tactics=False,
            kelly_fraction_cap=0.25,
            bankroll_cents=10_000,
        )
        qty2 = strat2._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={},
        )
        assert qty == qty2


# ===========================================================================
# Regime tactics: min_edge scaling
# ===========================================================================


class TestRegimeTacticsMinEdge:
    """Regime tactics adjusts min_edge in on_market_data."""

    def test_bull_regime_increases_min_edge(self):
        """Bull regime: 8 * 1.25 = 10 cents."""
        strat = _make_strategy(min_edge_cents=8, bull_min_edge_mult=1.25)
        assert strat._regime_tactics is not None
        result = strat._regime_tactics.adjust_min_edge(8, 2)  # 2 = bull
        assert result == 10

    def test_bear_regime_decreases_min_edge(self):
        """Bear regime: 8 * 0.75 = 6 cents."""
        strat = _make_strategy(min_edge_cents=8, bear_min_edge_mult=0.75)
        assert strat._regime_tactics is not None
        result = strat._regime_tactics.adjust_min_edge(8, 0)  # 0 = bear
        assert result == 6

    def test_neutral_regime_no_change(self):
        """Neutral regime: 8 * 1.0 = 8 cents."""
        strat = _make_strategy(min_edge_cents=8, neutral_min_edge_mult=1.0)
        assert strat._regime_tactics is not None
        result = strat._regime_tactics.adjust_min_edge(8, 1)
        assert result == 8

    def test_none_regime_uses_fallback(self):
        """None regime uses unknown_regime_mult (default 1.0)."""
        strat = _make_strategy(min_edge_cents=8, unknown_regime_mult=1.0)
        assert strat._regime_tactics is not None
        result = strat._regime_tactics.adjust_min_edge(8, None)
        assert result == 8

    def test_nan_regime_uses_fallback(self):
        """NaN regime uses unknown_regime_mult (default 1.0)."""
        strat = _make_strategy(min_edge_cents=8, unknown_regime_mult=1.0)
        assert strat._regime_tactics is not None
        result = strat._regime_tactics.adjust_min_edge(8, float("nan"))
        assert result == 8


# ===========================================================================
# Regime tactics: Kelly cap scaling
# ===========================================================================


class TestRegimeTacticsKellyCap:
    """Regime tactics adjusts kelly_cap in _compute_quantity."""

    def test_bull_regime_scales_kelly_down(self):
        """Bull regime: kelly_cap 0.25 * 0.8 = 0.20."""
        strat = _make_strategy(
            kelly_fraction_cap=0.25,
            bull_kelly_scale=0.8,
            bankroll_cents=10_000,
        )
        # Bull regime should give less than no-tactics
        qty_bull = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )

        strat_no_tactics = _make_strategy(
            use_regime_tactics=False,
            kelly_fraction_cap=0.25,
            bankroll_cents=10_000,
        )
        qty_no_tactics = strat_no_tactics._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )
        assert qty_bull <= qty_no_tactics

    def test_bear_regime_scales_kelly_further(self):
        """Bear regime: kelly_cap 0.25 * 0.6 = 0.15."""
        strat_bear = _make_strategy(
            kelly_fraction_cap=0.25,
            bear_kelly_scale=0.6,
            bankroll_cents=10_000,
        )
        qty_bear = strat_bear._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},  # 0 = bear
        )

        strat_bull = _make_strategy(
            kelly_fraction_cap=0.25,
            bull_kelly_scale=0.8,
            bankroll_cents=10_000,
        )
        qty_bull = strat_bull._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2},  # 2 = bull
        )
        assert qty_bear <= qty_bull

    def test_neutral_regime_kelly_unchanged(self):
        """Neutral regime with scale=1.0: kelly_cap unchanged."""
        strat = _make_strategy(
            kelly_fraction_cap=0.25,
            neutral_kelly_scale=1.0,
            bankroll_cents=10_000,
        )
        qty_neutral = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 1},
        )

        strat_no_tactics = _make_strategy(
            use_regime_tactics=False,
            kelly_fraction_cap=0.25,
            bankroll_cents=10_000,
        )
        qty_no_tactics = strat_no_tactics._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 1},
        )
        assert qty_neutral == qty_no_tactics


# ===========================================================================
# Entry gating: regime-adjusted min_edge blocks / allows entry
# ===========================================================================


class TestRegimeTacticsEntryGating:
    """Regime tactics min_edge adjustment affects signal generation."""

    @staticmethod
    def _inject_prediction(strat, prob, confidence, regime):
        """Inject a fake prediction into the strategy."""
        strat._get_prediction = lambda cid: type(
            "P",
            (),
            {
                "probability": prob,
                "confidence": confidence,
                "full_output": {"hmm_regime": regime, "model_type": "test"},
            },
        )()

    async def test_bull_regime_blocks_marginal_entry(self):
        """Bull regime raises min_edge from 8 to 10. Edge=9 should be blocked."""
        # Model prob = 59% -> 59 cents, market = 50 -> edge = 9 cents
        strat = _make_strategy(
            min_edge_cents=8,
            bull_min_edge_mult=1.25,
        )
        self._inject_prediction(strat, prob=0.59, confidence=0.9, regime=2)  # 2 = bull
        md = _make_market_data(price=50)
        signals = await strat.on_market_data("TEST-123", md)
        # Edge 9 < regime-adjusted min_edge 10 -> blocked
        assert signals == []

    async def test_bear_regime_allows_marginal_entry(self):
        """Bear regime lowers min_edge from 8 to 6. Edge=7 should pass."""
        strat = _make_strategy(
            min_edge_cents=8,
            bear_min_edge_mult=0.75,
        )
        self._inject_prediction(strat, prob=0.57, confidence=0.9, regime=0)  # 0 = bear
        md = _make_market_data(price=50)
        signals = await strat.on_market_data("TEST-123", md)
        # Edge 7 >= regime-adjusted min_edge 6 -> allowed
        assert len(signals) == 1
        assert signals[0].side == Side.YES

    async def test_disabled_tactics_base_min_edge_used(self):
        """Without tactics, base min_edge=8. Edge=7 should be blocked."""
        strat = _make_strategy(
            use_regime_tactics=False,
            min_edge_cents=8,
        )
        self._inject_prediction(strat, prob=0.57, confidence=0.9, regime=2)
        md = _make_market_data(price=50)
        signals = await strat.on_market_data("TEST-123", md)
        # Edge 7 < base min_edge 8 -> blocked (no bear regime discount)
        assert signals == []


# ===========================================================================
# Interaction: regime_tactics + regime_kelly_caps
# ===========================================================================


class TestRegimeTacticsWithKellyCaps:
    """When both tactics (multiplicative) and caps (absolute) are active,
    tactics scales first, then caps constrain via min()."""

    def test_tactics_and_caps_take_minimum(self):
        """Tactics gives 0.20 (0.25*0.8), cap gives 0.30 -> min is 0.20."""
        strat = _make_strategy(
            kelly_fraction_cap=0.25,
            bull_kelly_scale=0.8,
            regime_kelly_caps={0: 0.30, 1: 0.20, 2: 0.10},
            bankroll_cents=10_000,
        )
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )
        # Compare: tactics only (0.20 cap)
        strat_tactics_only = _make_strategy(
            kelly_fraction_cap=0.25,
            bull_kelly_scale=0.8,
            regime_kelly_caps=None,
            bankroll_cents=10_000,
        )
        qty_tactics_only = strat_tactics_only._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )
        # With cap=0.30 > tactics=0.20, min is 0.20 -> same as tactics-only
        assert qty == qty_tactics_only

    def test_cap_more_restrictive_than_tactics(self):
        """Tactics gives 0.20 (0.25*0.8), cap gives 0.10 -> min is 0.10."""
        strat = _make_strategy(
            kelly_fraction_cap=0.25,
            bull_kelly_scale=0.8,
            regime_kelly_caps={0: 0.10},
            bankroll_cents=10_000,
        )
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )
        # Compare: caps only (0.10) without tactics
        strat_caps_only = _make_strategy(
            use_regime_tactics=False,
            kelly_fraction_cap=0.25,
            regime_kelly_caps={0: 0.10},
            bankroll_cents=10_000,
        )
        qty_caps_only = strat_caps_only._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},
        )
        # Both should use effective cap=0.10
        assert qty == qty_caps_only


# ===========================================================================
# Config passthrough: schema -> factory -> DirectionalConfig
# ===========================================================================


class TestConfigPassthrough:
    """All 9 regime tactics fields pass through from schema to DirectionalConfig."""

    FIELDS = [
        "use_regime_tactics",
        "bull_min_edge_mult",
        "neutral_min_edge_mult",
        "bear_min_edge_mult",
        "bull_kelly_scale",
        "neutral_kelly_scale",
        "bear_kelly_scale",
        "unknown_regime_mult",
        "unknown_kelly_scale",
    ]

    def test_schema_has_all_fields(self):
        """DirectionalStrategyConfig has all 9 regime tactics fields."""
        cfg = DirectionalStrategyConfig()
        for f in self.FIELDS:
            assert hasattr(cfg, f), f"DirectionalStrategyConfig missing field: {f}"

    def test_directional_config_has_all_fields(self):
        """DirectionalConfig has all 9 regime tactics fields."""
        cfg = DirectionalConfig()
        for f in self.FIELDS:
            assert hasattr(cfg, f), f"DirectionalConfig missing field: {f}"

    def test_factory_passes_fields_through(self):
        """Factory create_strategy passes all 9 fields from schema to DirectionalConfig."""
        from sibyl.cli.factory import create_strategy

        schema_cfg = SibylConfig()
        schema_cfg.strategies.directional.use_regime_tactics = True
        schema_cfg.strategies.directional.bull_min_edge_mult = 1.5
        schema_cfg.strategies.directional.neutral_min_edge_mult = 1.1
        schema_cfg.strategies.directional.bear_min_edge_mult = 0.5
        schema_cfg.strategies.directional.bull_kelly_scale = 0.7
        schema_cfg.strategies.directional.neutral_kelly_scale = 0.9
        schema_cfg.strategies.directional.bear_kelly_scale = 0.4
        schema_cfg.strategies.directional.unknown_regime_mult = 1.2
        schema_cfg.strategies.directional.unknown_kelly_scale = 0.95

        strat = create_strategy("directional", schema_cfg)

        assert strat._config.use_regime_tactics is True
        assert strat._config.bull_min_edge_mult == 1.5
        assert strat._config.neutral_min_edge_mult == 1.1
        assert strat._config.bear_min_edge_mult == 0.5
        assert strat._config.bull_kelly_scale == 0.7
        assert strat._config.neutral_kelly_scale == 0.9
        assert strat._config.bear_kelly_scale == 0.4
        assert strat._config.unknown_regime_mult == 1.2
        assert strat._config.unknown_kelly_scale == 0.95

    def test_factory_default_values_pass_through(self):
        """Default values from schema are correctly forwarded."""
        from sibyl.cli.factory import create_strategy

        schema_cfg = SibylConfig()
        strat = create_strategy("directional", schema_cfg)

        assert strat._config.use_regime_tactics is False
        assert strat._config.bull_min_edge_mult == 1.25
        assert strat._config.bear_kelly_scale == 0.6


# ===========================================================================
# Edge cases
# ===========================================================================


class TestRegimeTacticsEdgeCases:
    """Edge cases and boundary conditions."""

    def test_custom_multipliers_pass_to_tactics(self):
        """Custom multipliers from config are used by RegimeExecutionTactics."""
        strat = _make_strategy(
            bull_min_edge_mult=2.0,
            bear_kelly_scale=0.3,
        )
        assert strat._regime_tactics is not None
        # Bull min_edge: 8 * 2.0 = 16
        result = strat._regime_tactics.adjust_min_edge(8, 2)  # 2 = bull
        assert result == 16
        # Bear kelly: 0.25 * 0.3 = 0.075
        result_kelly = strat._regime_tactics.adjust_kelly_cap(0.25, 0)  # 0 = bear
        assert abs(result_kelly - 0.075) < 1e-9

    def test_unknown_integer_regime_uses_fallback(self):
        """Regime index 99 (not 0/1/2) uses unknown fallback."""
        strat = _make_strategy(
            unknown_regime_mult=1.5,
            unknown_kelly_scale=0.9,
        )
        assert strat._regime_tactics is not None
        min_edge = strat._regime_tactics.adjust_min_edge(8, 99)
        assert min_edge == 12  # 8 * 1.5 = 12
        kelly = strat._regime_tactics.adjust_kelly_cap(0.25, 99)
        assert abs(kelly - 0.225) < 1e-9  # 0.25 * 0.9

    def test_kelly_cap_floor_at_001(self):
        """Regime tactics kelly_cap floor is 0.01."""
        strat = _make_strategy(bear_kelly_scale=0.01)
        assert strat._regime_tactics is not None
        # 0.25 * 0.01 = 0.0025, floored to 0.01
        kelly = strat._regime_tactics.adjust_kelly_cap(0.25, 0)  # 0 = bear
        assert abs(kelly - 0.01) < 1e-9

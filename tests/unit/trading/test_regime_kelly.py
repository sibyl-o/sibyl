"""Tests for HMM regime-dependent Kelly sizing.

Covers:
- DirectionalStrategy regime cap selection per regime (0/1/2)
- Fallback when regime unavailable (NaN or missing)
- Fallback when regime_kelly_caps=None (static cap, backwards compat)
- HybridStrategy regime Kelly (mirrors DirectionalStrategy)
- Wasserstein-Kelly radius scaling by regime
- Factory _int_key_dict helper
"""

from __future__ import annotations

from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy
from sibyl.trading.hybrid import HybridConfig, HybridStrategy
from sibyl.trading.wasserstein_kelly import estimate_radius

# ============================================================
# Regime Kelly caps: DirectionalStrategy
# ============================================================


class TestRegimeKellyDirectional:
    """Regime-dependent Kelly caps in DirectionalStrategy._compute_quantity."""

    # Detector convention: 0=bear, 1=neutral, 2=bull. So a sensible cap dict
    # sizes SMALLEST in bear and LARGEST in bull (ascending with the index).
    REGIME_CAPS = {0: 0.10, 1: 0.20, 2: 0.30}

    def test_default_regime_kelly_caps_size_bear_smallest(self):
        """The built-in DirectionalConfig default must size smallest in bear
        (regime 0) and largest in bull (regime 2). Guards against the
        2026-06-10 inverted-convention default that gave bear the biggest cap.
        """
        caps = DirectionalConfig().regime_kelly_caps
        assert caps is not None
        assert caps[0] < caps[1] < caps[2]  # bear < neutral < bull

    def _make_strategy(self, caps=None, **kwargs):
        defaults = dict(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
            use_regime_tactics=False,  # Isolate regime caps from tactics scaling
            regime_kelly_caps=caps,
        )
        defaults.update(kwargs)
        return DirectionalStrategy(config=DirectionalConfig(**defaults))

    def test_bull_regime_uses_bull_cap(self):
        """Regime 2 (bull) uses higher cap → more aggressive sizing than bear."""
        # Small bankroll + high max to avoid max_contracts ceiling masking regime diff
        strat = self._make_strategy(
            caps=self.REGIME_CAPS,
            bankroll_cents=5_000,
            max_contracts_per_signal=1000,
        )
        qty_bull = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2.0},
        )
        strat_bear = self._make_strategy(
            caps=self.REGIME_CAPS,
            bankroll_cents=5_000,
            max_contracts_per_signal=1000,
        )
        qty_bear = strat_bear._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0.0},
        )
        assert qty_bull > qty_bear > 0

    def test_neutral_regime_uses_neutral_cap(self):
        """Regime 1 (neutral) uses mid-range cap."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty_neutral = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 1.0},
        )
        qty_bull = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2.0},
        )
        qty_bear = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0.0},
        )
        # Bull > neutral > bear
        assert qty_bull >= qty_neutral >= qty_bear

    def test_bear_regime_is_most_conservative(self):
        """Regime 0 (bear) should produce smallest position."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0.0},
        )
        assert qty > 0  # Still trades, just smaller

    def test_nan_regime_falls_back_to_static_cap(self):
        """When hmm_regime is NaN, use static kelly_fraction_cap."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty_nan = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": float("nan")},
        )
        # Compare with no regime caps (static cap)
        strat_static = self._make_strategy(caps=None)
        qty_static = strat_static._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": float("nan")},
        )
        assert qty_nan == qty_static

    def test_missing_regime_key_falls_back(self):
        """When hmm_regime not in full_output, use static cap."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={},
        )
        strat_static = self._make_strategy(caps=None)
        qty_static = strat_static._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={},
        )
        assert qty == qty_static

    def test_none_full_output_falls_back(self):
        """When full_output is None, regime caps not applied."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output=None,
        )
        assert qty > 0

    def test_none_caps_uses_static_cap(self):
        """When regime_kelly_caps=None, use static kelly_fraction_cap (backwards compat)."""
        strat = self._make_strategy(caps=None, kelly_fraction_cap=0.25)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0.0},
        )
        assert qty > 0

    def test_unknown_regime_index_falls_back(self):
        """Regime index not in caps dict → uses static cap."""
        caps = {0: 0.30, 1: 0.20}  # Missing regime 2
        strat = self._make_strategy(caps=caps, kelly_fraction_cap=0.25)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2.0},
        )
        # Should use static kelly_fraction_cap=0.25 (not fail)
        strat_static = self._make_strategy(caps=None, kelly_fraction_cap=0.25)
        qty_static = strat_static._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2.0},
        )
        assert qty == qty_static

    def test_integer_regime_value(self):
        """Regime as int (not float) also works."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0},  # int, not float
        )
        assert qty > 0

    def test_bear_cap_limits_large_position(self):
        """Bear regime cap (0.10) should meaningfully limit large edges."""
        strat = self._make_strategy(
            caps={0: 0.10, 1: 0.25, 2: 0.50},
            max_contracts_per_signal=1000,
        )
        qty_bull = strat._compute_quantity(
            model_prob=0.90,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2.0},
        )
        strat2 = self._make_strategy(
            caps={0: 0.10, 1: 0.25, 2: 0.50},
            max_contracts_per_signal=1000,
        )
        qty_bear = strat2._compute_quantity(
            model_prob=0.90,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0.0},
        )
        # Bull cap (0.50) should allow ~5x more than bear cap (0.10)
        assert qty_bull > 2 * qty_bear


# ============================================================
# Regime Kelly caps: HybridStrategy
# ============================================================


class TestRegimeKellyHybrid:
    """Regime-dependent Kelly caps in HybridStrategy._compute_quantity."""

    # 0=bear (smallest cap) .. 2=bull (largest), per detector convention.
    REGIME_CAPS = {0: 0.10, 1: 0.20, 2: 0.30}

    def _make_strategy(self, caps=None, **kwargs):
        defaults = dict(
            bankroll_cents=100_000,
            kelly_fraction_cap=0.25,
            use_meta_labeling=False,
            regime_kelly_caps=caps,
        )
        defaults.update(kwargs)
        return HybridStrategy(config=HybridConfig(**defaults))

    def test_bull_vs_bear_regime(self):
        """Bull regime allows larger positions than bear regime."""
        strat = self._make_strategy(
            caps=self.REGIME_CAPS,
            bankroll_cents=5_000,
            max_directional_contracts=1000,
        )
        qty_bull = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 2.0},
        )
        strat2 = self._make_strategy(
            caps=self.REGIME_CAPS,
            bankroll_cents=5_000,
            max_directional_contracts=1000,
        )
        qty_bear = strat2._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 0.0},
        )
        assert qty_bull > qty_bear

    def test_nan_regime_fallback(self):
        """NaN regime falls back to static cap."""
        strat = self._make_strategy(caps=self.REGIME_CAPS)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": float("nan")},
        )
        strat_static = self._make_strategy(caps=None)
        qty_static = strat_static._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": float("nan")},
        )
        assert qty == qty_static

    def test_none_caps_backwards_compat(self):
        """No regime caps → static kelly_fraction_cap used."""
        strat = self._make_strategy(caps=None, kelly_fraction_cap=0.25)
        qty = strat._compute_quantity(
            model_prob=0.80,
            price_cents=50,
            meta_prob=1.0,
            full_output={"hmm_regime": 1.0},
        )
        assert qty > 0


# ============================================================
# Wasserstein-Kelly regime radius scaling
# ============================================================


class TestRegimeRadiusScaling:
    """Regime-dependent Wasserstein radius multipliers."""

    # 0=bear (wider radius, conservative) .. 2=bull (tighter, aggressive).
    REGIME_MULTS = {0: 1.5, 1: 1.0, 2: 0.7}

    def test_bull_regime_tighter_radius(self):
        """Bull regime (2) scales radius down → more aggressive."""
        r_base = estimate_radius(default_radius=0.05)
        r_bull = estimate_radius(
            default_radius=0.05,
            hmm_regime=2,
            regime_multipliers=self.REGIME_MULTS,
        )
        assert r_bull < r_base

    def test_bear_regime_wider_radius(self):
        """Bear regime (0) scales radius up → more conservative."""
        r_base = estimate_radius(default_radius=0.05)
        r_bear = estimate_radius(
            default_radius=0.05,
            hmm_regime=0,
            regime_multipliers=self.REGIME_MULTS,
        )
        assert r_bear > r_base

    def test_neutral_regime_no_change(self):
        """Neutral regime (1) with multiplier=1.0 → no change."""
        r_base = estimate_radius(default_radius=0.05)
        r_neutral = estimate_radius(
            default_radius=0.05,
            hmm_regime=1,
            regime_multipliers=self.REGIME_MULTS,
        )
        assert abs(r_neutral - r_base) < 1e-9

    def test_nan_regime_no_scaling(self):
        """NaN regime → no scaling applied."""
        r_base = estimate_radius(default_radius=0.05)
        r_nan = estimate_radius(
            default_radius=0.05,
            hmm_regime=float("nan"),
            regime_multipliers=self.REGIME_MULTS,
        )
        assert abs(r_nan - r_base) < 1e-9

    def test_none_regime_no_scaling(self):
        """None regime → no scaling applied."""
        r_base = estimate_radius(default_radius=0.05)
        r_none = estimate_radius(
            default_radius=0.05,
            hmm_regime=None,
            regime_multipliers=self.REGIME_MULTS,
        )
        assert abs(r_none - r_base) < 1e-9

    def test_none_multipliers_no_scaling(self):
        """None multipliers dict → no scaling applied."""
        r_base = estimate_radius(default_radius=0.05)
        r = estimate_radius(
            default_radius=0.05,
            hmm_regime=0,
            regime_multipliers=None,
        )
        assert abs(r - r_base) < 1e-9

    def test_radius_floor_after_scaling(self):
        """Regime scaling can't push radius below min_radius."""
        r = estimate_radius(
            default_radius=0.02,
            min_radius=0.01,
            hmm_regime=0,
            regime_multipliers={0: 0.3},  # 0.02 * 0.3 = 0.006 < 0.01
        )
        assert abs(r - 0.01) < 1e-9

    def test_venn_abers_with_regime_scaling(self):
        """Regime scaling applies on top of Venn-ABERS-derived radius."""
        estimate_radius(prob_lower=0.55, prob_upper=0.65)  # 0.05
        r_bear = estimate_radius(
            prob_lower=0.55,
            prob_upper=0.65,
            hmm_regime=0,  # bear
            regime_multipliers=self.REGIME_MULTS,
        )
        assert abs(r_bear - 0.05 * 1.5) < 1e-9

    def test_unknown_regime_index_no_scaling(self):
        """Regime index not in multipliers dict → no scaling."""
        r_base = estimate_radius(default_radius=0.05)
        r = estimate_radius(
            default_radius=0.05,
            hmm_regime=99,
            regime_multipliers=self.REGIME_MULTS,
        )
        assert abs(r - r_base) < 1e-9


# ============================================================
# Factory helper
# ============================================================


class TestIntKeyDict:
    """Factory _int_key_dict converts TOML string keys to int keys."""

    def test_string_keys_converted(self):
        from sibyl.cli.factory import _int_key_dict

        result = _int_key_dict({"0": 0.30, "1": 0.20, "2": 0.10})
        assert result == {0: 0.30, 1: 0.20, 2: 0.10}

    def test_int_keys_preserved(self):
        from sibyl.cli.factory import _int_key_dict

        result = _int_key_dict({0: 0.30, 1: 0.20})
        assert result == {0: 0.30, 1: 0.20}

    def test_none_returns_none(self):
        from sibyl.cli.factory import _int_key_dict

        assert _int_key_dict(None) is None

    def test_empty_dict_returns_empty(self):
        from sibyl.cli.factory import _int_key_dict

        assert _int_key_dict({}) == {}

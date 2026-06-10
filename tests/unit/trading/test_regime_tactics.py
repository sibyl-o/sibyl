"""Tests for RegimeExecutionTactics -- regime-conditional min_edge and Kelly."""

from __future__ import annotations

import pytest

from sibyl.trading.regime_tactics import (
    REGIME_BEAR,
    REGIME_BULL,
    REGIME_NEUTRAL,
    RegimeExecutionTactics,
    RegimeTacticsConfig,
)

# ── Config defaults & immutability ──────────────────────────────────────


class TestRegimeTacticsConfig:
    def test_defaults(self):
        cfg = RegimeTacticsConfig()
        assert cfg.bull_min_edge_mult == 1.25
        assert cfg.neutral_min_edge_mult == 1.0
        assert cfg.bear_min_edge_mult == 0.75
        assert cfg.bull_kelly_scale == 0.8
        assert cfg.neutral_kelly_scale == 1.0
        assert cfg.bear_kelly_scale == 0.6
        assert cfg.unknown_regime_mult == 1.0
        assert cfg.unknown_kelly_scale == 1.0

    def test_frozen(self):
        cfg = RegimeTacticsConfig()
        with pytest.raises(AttributeError):
            cfg.bull_min_edge_mult = 2.0  # type: ignore[misc]

    def test_negative_edge_mult_rejected(self):
        with pytest.raises(ValueError, match="bull_min_edge_mult must be > 0"):
            RegimeTacticsConfig(bull_min_edge_mult=-0.5)

    def test_zero_edge_mult_rejected(self):
        with pytest.raises(ValueError, match="bear_min_edge_mult must be > 0"):
            RegimeTacticsConfig(bear_min_edge_mult=0.0)

    def test_kelly_scale_above_one_rejected(self):
        with pytest.raises(ValueError, match="bull_kelly_scale must be in"):
            RegimeTacticsConfig(bull_kelly_scale=1.5)

    def test_kelly_scale_zero_rejected(self):
        with pytest.raises(ValueError, match="bear_kelly_scale must be in"):
            RegimeTacticsConfig(bear_kelly_scale=0.0)

    def test_negative_kelly_scale_rejected(self):
        with pytest.raises(ValueError, match="neutral_kelly_scale must be in"):
            RegimeTacticsConfig(neutral_kelly_scale=-0.1)

    def test_unknown_regime_mult_validation(self):
        with pytest.raises(ValueError, match="unknown_regime_mult must be > 0"):
            RegimeTacticsConfig(unknown_regime_mult=0.0)

    def test_unknown_kelly_scale_validation(self):
        with pytest.raises(ValueError, match="unknown_kelly_scale must be in"):
            RegimeTacticsConfig(unknown_kelly_scale=1.01)


# ── Min-edge adjustment ─────────────────────────────────────────────────


class TestAdjustMinEdge:
    def setup_method(self):
        self.tactics = RegimeExecutionTactics()

    def test_bull_widens_min_edge(self):
        """Bull regime: 8 * 1.25 = 10."""
        assert self.tactics.adjust_min_edge(8, REGIME_BULL) == 10

    def test_neutral_keeps_min_edge(self):
        """Neutral regime: 8 * 1.0 = 8."""
        assert self.tactics.adjust_min_edge(8, REGIME_NEUTRAL) == 8

    def test_bear_tightens_min_edge(self):
        """Bear regime: 8 * 0.75 = 6."""
        assert self.tactics.adjust_min_edge(8, REGIME_BEAR) == 6

    def test_none_regime_uses_fallback(self):
        """None regime -> unknown_regime_mult (1.0) -> unchanged."""
        assert self.tactics.adjust_min_edge(8, None) == 8

    def test_nan_regime_uses_fallback(self):
        """NaN regime -> unknown fallback."""
        assert self.tactics.adjust_min_edge(8, float("nan")) == 8

    def test_unknown_int_regime_uses_fallback(self):
        """Regime 99 is not mapped -> falls back to unknown."""
        assert self.tactics.adjust_min_edge(8, 99) == 8

    def test_min_edge_floor_at_one(self):
        """Even with a tiny base, the floor is 1 cent."""
        # bear * 0.75 on base=1 -> round(0.75) = 1
        assert self.tactics.adjust_min_edge(1, REGIME_BEAR) >= 1
        # Custom config with very small multiplier
        cfg = RegimeTacticsConfig(bear_min_edge_mult=0.01)
        tactics = RegimeExecutionTactics(cfg)
        # 1 * 0.01 = 0.01 -> round(0.01) = 0 -> clamped to 1
        assert tactics.adjust_min_edge(1, REGIME_BEAR) == 1

    def test_large_base_edge(self):
        """Large base edge scales proportionally."""
        result = self.tactics.adjust_min_edge(100, REGIME_BULL)
        assert result == 125  # 100 * 1.25

    def test_rounding(self):
        """Non-integer result is rounded."""
        # 5 * 0.75 = 3.75 -> round -> 4
        assert self.tactics.adjust_min_edge(5, REGIME_BEAR) == 4
        # 3 * 1.25 = 3.75 -> round -> 4
        assert self.tactics.adjust_min_edge(3, REGIME_BULL) == 4


# ── Kelly-cap adjustment ────────────────────────────────────────────────


class TestAdjustKellyCap:
    def setup_method(self):
        self.tactics = RegimeExecutionTactics()

    def test_bull_reduces_kelly(self):
        """Bull: 0.25 * 0.8 = 0.20."""
        result = self.tactics.adjust_kelly_cap(0.25, REGIME_BULL)
        assert abs(result - 0.20) < 1e-9

    def test_neutral_unchanged(self):
        """Neutral: 0.25 * 1.0 = 0.25."""
        result = self.tactics.adjust_kelly_cap(0.25, REGIME_NEUTRAL)
        assert abs(result - 0.25) < 1e-9

    def test_bear_reduces_kelly_more(self):
        """Bear: 0.25 * 0.6 = 0.15."""
        result = self.tactics.adjust_kelly_cap(0.25, REGIME_BEAR)
        assert abs(result - 0.15) < 1e-9

    def test_kelly_floor_at_001(self):
        """Tiny base cap -> floored at 0.01."""
        result = self.tactics.adjust_kelly_cap(0.01, REGIME_BEAR)
        assert result >= 0.01
        # 0.005 * 0.6 = 0.003 -> clamped to 0.01
        result = self.tactics.adjust_kelly_cap(0.005, REGIME_BEAR)
        assert abs(result - 0.01) < 1e-9

    def test_none_regime_fallback(self):
        result = self.tactics.adjust_kelly_cap(0.25, None)
        assert abs(result - 0.25) < 1e-9


# ── Combined adjust() ───────────────────────────────────────────────────


class TestAdjust:
    def setup_method(self):
        self.tactics = RegimeExecutionTactics()

    def test_adjust_returns_tuple(self):
        result = self.tactics.adjust(8, 0.25, REGIME_BULL)
        assert isinstance(result, tuple)
        assert len(result) == 2

    def test_adjust_bull(self):
        edge, kelly = self.tactics.adjust(8, 0.25, REGIME_BULL)
        assert edge == 10
        assert abs(kelly - 0.20) < 1e-9

    def test_adjust_bear(self):
        edge, kelly = self.tactics.adjust(8, 0.25, REGIME_BEAR)
        assert edge == 6
        assert abs(kelly - 0.15) < 1e-9

    def test_adjust_none_regime(self):
        edge, kelly = self.tactics.adjust(8, 0.25, None)
        assert edge == 8
        assert abs(kelly - 0.25) < 1e-9

    def test_adjust_matches_individual_calls(self):
        """adjust() == (adjust_min_edge(), adjust_kelly_cap())."""
        for regime in [REGIME_BULL, REGIME_NEUTRAL, REGIME_BEAR, None, 99]:
            edge, kelly = self.tactics.adjust(10, 0.30, regime)
            assert edge == self.tactics.adjust_min_edge(10, regime)
            assert abs(kelly - self.tactics.adjust_kelly_cap(0.30, regime)) < 1e-12


# ── Custom config ────────────────────────────────────────────────────────


class TestCustomConfig:
    def test_custom_multipliers(self):
        cfg = RegimeTacticsConfig(
            bull_min_edge_mult=2.0,
            bear_min_edge_mult=0.5,
            bull_kelly_scale=0.5,
            bear_kelly_scale=0.3,
        )
        tactics = RegimeExecutionTactics(cfg)

        assert tactics.adjust_min_edge(10, REGIME_BULL) == 20
        assert tactics.adjust_min_edge(10, REGIME_BEAR) == 5
        assert abs(tactics.adjust_kelly_cap(0.20, REGIME_BULL) - 0.10) < 1e-9
        assert abs(tactics.adjust_kelly_cap(0.20, REGIME_BEAR) - 0.06) < 1e-9

    def test_config_accessible(self):
        cfg = RegimeTacticsConfig(bull_min_edge_mult=1.5)
        tactics = RegimeExecutionTactics(cfg)
        assert tactics.config.bull_min_edge_mult == 1.5

    def test_default_config_when_none(self):
        tactics = RegimeExecutionTactics(None)
        assert tactics.config == RegimeTacticsConfig()


# ── Regime constants ─────────────────────────────────────────────────────


# ── adjust_from_state() — composite regime overlay ─────────────────────


from sibyl.learning.regime_state import RegimeState  # noqa: E402


class TestAdjustFromState:
    def setup_method(self):
        self.tactics = RegimeExecutionTactics()

    def test_none_state_fallback(self):
        """None state → same as adjust(None)."""
        edge, kelly = self.tactics.adjust_from_state(8, 0.25, None)
        assert edge == 8
        assert abs(kelly - 0.25) < 1e-9

    def test_all_none_fields_fallback(self):
        """RegimeState with all None fields → same as adjust(None)."""
        state = RegimeState()
        edge, kelly = self.tactics.adjust_from_state(8, 0.25, state)
        assert edge == 8
        assert abs(kelly - 0.25) < 1e-9

    def test_hmm_only(self):
        """HMM regime applied, no overlay."""
        state = RegimeState(hmm_regime=REGIME_BEAR)
        edge, kelly = self.tactics.adjust_from_state(8, 0.25, state)
        assert edge == 6  # bear: 8 * 0.75
        assert abs(kelly - 0.15) < 1e-9  # bear: 0.25 * 0.6

    def test_crisis_macro_halves_kelly(self):
        """macro_regime=3 → Kelly × 0.5."""
        state = RegimeState(hmm_regime=REGIME_NEUTRAL, macro_regime=3)
        _, kelly = self.tactics.adjust_from_state(8, 0.25, state)
        assert abs(kelly - 0.125) < 1e-9  # 0.25 * 1.0 * 0.5

    def test_credit_risk_off(self):
        """credit_regime=2 → Kelly × 0.7."""
        state = RegimeState(hmm_regime=REGIME_NEUTRAL, credit_regime=2)
        _, kelly = self.tactics.adjust_from_state(8, 0.25, state)
        assert abs(kelly - 0.175) < 1e-9  # 0.25 * 1.0 * 0.7

    def test_panic_quadrant(self):
        """vix_cor_quadrant=3 → Kelly × 0.3."""
        state = RegimeState(hmm_regime=REGIME_NEUTRAL, vix_cor_quadrant=3)
        _, kelly = self.tactics.adjust_from_state(8, 0.25, state)
        assert abs(kelly - 0.075) < 1e-9  # 0.25 * 1.0 * 0.3

    def test_compound_all_overlays(self):
        """All three overlays compound multiplicatively."""
        state = RegimeState(
            hmm_regime=REGIME_BEAR,
            macro_regime=3,
            credit_regime=2,
            vix_cor_quadrant=3,
        )
        _, kelly = self.tactics.adjust_from_state(8, 0.25, state)
        # bear: 0.25 * 0.6 = 0.15
        # crisis: 0.15 * 0.5 = 0.075
        # risk_off: 0.075 * 0.7 = 0.0525
        # panic: 0.0525 * 0.3 = 0.01575
        assert abs(kelly - 0.01575) < 1e-9

    def test_kelly_floor_at_001(self):
        """Even with extreme compounding, Kelly floored at 0.01."""
        state = RegimeState(
            hmm_regime=REGIME_BEAR,
            macro_regime=3,
            credit_regime=2,
            vix_cor_quadrant=3,
        )
        _, kelly = self.tactics.adjust_from_state(8, 0.05, state)
        # 0.05 * 0.6 * 0.5 * 0.7 * 0.3 = 0.00315 → floored to 0.01
        assert abs(kelly - 0.01) < 1e-9


# ── End-to-end convention guard (regression: 2026-06-10 sign-flip) ───


class TestRegimeConventionMatchesDetectorOutput:
    """Guard that regime_tactics acts on the SAME integer convention the
    HMM detector actually emits.

    ``HMMRegimeDetector.predict`` builds ``hmm_regime`` from ``state_order``
    sorted ASCENDING by mean return (hmm_regime.py:107-111), i.e.
    **0=bear, 1=neutral, 2=bull** — matching conformal_prediction.py:479 and
    the equities feature series. ``directional.py`` feeds that raw integer
    straight into ``adjust()``, so regime_tactics MUST treat the literal 0 as
    bear (capital preservation = smallest bets) and 2 as bull. Asserting the
    end-to-end semantic (not the named constants) means a future re-inversion
    of the constants is caught here even if the symbolic tests stay green.
    """

    DETECTOR_BEAR = 0
    DETECTOR_BULL = 2

    def test_detector_bear_value_sizes_smaller_than_bull(self):
        tactics = RegimeExecutionTactics()
        kelly_bear = tactics.adjust_kelly_cap(0.25, self.DETECTOR_BEAR)
        kelly_bull = tactics.adjust_kelly_cap(0.25, self.DETECTOR_BULL)
        # Bear = the worst regime = the smallest position sizing.
        assert kelly_bear < kelly_bull

    def test_detector_bear_value_uses_bear_kelly_scale(self):
        tactics = RegimeExecutionTactics()
        # bear_kelly_scale = 0.6 → 0.25 * 0.6 = 0.15
        assert tactics.adjust_kelly_cap(0.25, self.DETECTOR_BEAR) == pytest.approx(0.15)

    def test_detector_bull_value_uses_bull_kelly_scale(self):
        tactics = RegimeExecutionTactics()
        # bull_kelly_scale = 0.8 → 0.25 * 0.8 = 0.20
        assert tactics.adjust_kelly_cap(0.25, self.DETECTOR_BULL) == pytest.approx(0.20)

    def test_detector_bear_value_loosens_min_edge(self):
        tactics = RegimeExecutionTactics()
        # bear_min_edge_mult = 0.75 → 8 * 0.75 = 6 (accept smaller edges)
        assert tactics.adjust_min_edge(8, self.DETECTOR_BEAR) == 6


# ── Regime constants ─────────────────────────────────────────────────


class TestRegimeConstants:
    def test_regime_values(self):
        # Detector convention: 0=bear (lowest mean return), 2=bull.
        assert REGIME_BEAR == 0
        assert REGIME_NEUTRAL == 1
        assert REGIME_BULL == 2

    def test_float_regime_coerced(self):
        """Float regime values are coerced to int."""
        tactics = RegimeExecutionTactics()
        # 2.0 -> int(2) -> bull (widen min_edge ×1.25)
        assert tactics.adjust_min_edge(8, 2.0) == 10
        # 0.0 -> int(0) -> bear (tighten min_edge ×0.75)
        assert tactics.adjust_min_edge(8, 0.0) == 6


# ============================================================
# Character-Based Adjustments
# ============================================================


class TestCharacterAdjustments:
    """Tests for adjust_for_character on RegimeExecutionTactics."""

    def test_calm_no_change(self):
        """Calm character → no adjustment."""
        tactics = RegimeExecutionTactics()
        edge, kelly = tactics.adjust_for_character(10, 0.25, "calm")
        assert edge == 10
        assert abs(kelly - 0.25) < 1e-10

    def test_trending_reduces_slightly(self):
        """Trending → edge × 0.9, kelly × 0.9."""
        tactics = RegimeExecutionTactics()
        edge, kelly = tactics.adjust_for_character(10, 0.25, "trending")
        assert edge == 9  # round(10 * 0.9)
        assert abs(kelly - 0.225) < 1e-10

    def test_volatile_widens_edge_reduces_kelly(self):
        """Volatile → edge × 1.3, kelly × 0.6."""
        tactics = RegimeExecutionTactics()
        edge, kelly = tactics.adjust_for_character(10, 0.25, "volatile")
        assert edge == 13
        assert abs(kelly - 0.15) < 1e-10

    def test_crisis_maximum_protection(self):
        """Crisis → edge × 1.5, kelly × 0.3."""
        tactics = RegimeExecutionTactics()
        edge, kelly = tactics.adjust_for_character(10, 0.25, "crisis")
        assert edge == 15
        assert abs(kelly - 0.075) < 1e-10

    def test_none_character_passthrough(self):
        """None character → no adjustment."""
        tactics = RegimeExecutionTactics()
        edge, kelly = tactics.adjust_for_character(10, 0.25, None)
        assert edge == 10
        assert abs(kelly - 0.25) < 1e-10

    def test_custom_multipliers(self):
        """Custom character multiplier dict overrides defaults."""
        tactics = RegimeExecutionTactics()
        custom = {"calm": (2.0, 0.5), "crisis": (3.0, 0.1)}
        edge, kelly = tactics.adjust_for_character(10, 0.25, "calm", custom)
        assert edge == 20
        assert abs(kelly - 0.125) < 1e-10

    def test_adjust_from_state_with_character(self):
        """adjust_from_state picks up character field from RegimeState."""
        from sibyl.learning.regime_state import RegimeState

        tactics = RegimeExecutionTactics()
        state = RegimeState(
            hmm_regime=1,  # neutral → no HMM scaling
            character="volatile",
        )
        edge, kelly = tactics.adjust_from_state(10, 0.25, state)
        # HMM neutral: edge=10, kelly=0.25
        # Character volatile: edge*1.3=13, kelly*0.6=0.15
        assert edge == 13
        assert abs(kelly - 0.15) < 1e-10

    def test_adjust_from_state_character_none(self):
        """adjust_from_state with no character → no character adjustment."""
        from sibyl.learning.regime_state import RegimeState

        tactics = RegimeExecutionTactics()
        state = RegimeState(hmm_regime=1)  # neutral, no character
        edge, kelly = tactics.adjust_from_state(10, 0.25, state)
        # Only HMM neutral: edge=10, kelly=0.25
        assert edge == 10
        assert abs(kelly - 0.25) < 1e-10

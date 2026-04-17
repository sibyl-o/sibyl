"""Tests for recession probability detector."""

from __future__ import annotations

import pytest


class TestRecessionProbDetector:
    def test_no_inputs_returns_base_probability(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        signal = det.predict()
        assert 0 < signal.prob < 1
        assert signal.yield_10y_2y is None
        assert signal.hy_oas_z is None

    def test_inverted_yield_curve_raises_probability(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        normal = det.predict(yield_10y_2y=1.5)
        inverted = det.predict(yield_10y_2y=-0.5)
        assert inverted.prob > normal.prob
        assert inverted.prob > 0.20  # Inverted curve = elevated recession risk

    def test_wide_hy_oas_raises_probability(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        tight = det.predict(hy_oas_bps=300)
        wide = det.predict(hy_oas_bps=700)
        assert wide.prob > tight.prob

    def test_ism_below_50_raises_probability(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        healthy = det.predict(ism_pmi=55)
        contracting = det.predict(ism_pmi=45)
        assert contracting.prob > healthy.prob

    def test_combined_stress_very_high_probability(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        signal = det.predict(
            yield_10y_2y=-0.5,
            yield_10y_3m=-1.0,
            hy_oas_bps=800,
            ism_pmi=42,
        )
        assert signal.prob > 0.8
        assert signal.is_high is True
        assert signal.is_elevated is True

    def test_benign_conditions_low_probability(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        signal = det.predict(
            yield_10y_2y=2.0,
            yield_10y_3m=2.5,
            hy_oas_bps=300,
            ism_pmi=58,
        )
        assert signal.prob < 0.10
        assert signal.is_high is False
        assert signal.is_elevated is False

    def test_hy_oas_zscore_with_stats(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        signal = det.predict(
            hy_oas_bps=600,
            hy_oas_252d_mean=400,
            hy_oas_252d_std=80,
        )
        # z = (600-400)/80 = 2.5 — significantly elevated
        assert signal.hy_oas_z is not None
        assert signal.hy_oas_z == pytest.approx(2.5)

    def test_custom_coefficients(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        # Very bearish coefficients
        det = RecessionProbDetector(
            coefficients={
                "intercept": 0.0,
                "yield_10y_2y": -10.0,
                "yield_10y_3m": 0.0,
                "hy_oas_z": 0.0,
                "ism_pmi_below_50": 0.0,
            }
        )
        signal = det.predict(yield_10y_2y=-0.3)
        assert signal.prob > 0.90

    def test_predict_from_macro_none(self) -> None:
        from sibyl.learning.recession_detector import RecessionProbDetector

        det = RecessionProbDetector()
        signal = det.predict_from_macro(None)
        assert 0 < signal.prob < 1


class TestRecessionInRegimeState:
    def test_regime_state_has_recession_prob(self) -> None:
        from sibyl.learning.regime_state import RegimeState

        state = RegimeState(recession_prob=0.35)
        assert state.recession_prob == 0.35

    def test_regime_state_has_earnings_season(self) -> None:
        from sibyl.learning.regime_state import RegimeState

        state = RegimeState(earnings_season_intensity=0.45)
        assert state.earnings_season_intensity == 0.45


class TestRecessionInRegimeTactics:
    def test_high_recession_prob_halves_kelly(self) -> None:
        from sibyl.learning.regime_state import RegimeState
        from sibyl.trading.regime_tactics import RegimeExecutionTactics

        tactics = RegimeExecutionTactics()
        state = RegimeState(recession_prob=0.50)

        _, kelly = tactics.adjust_from_state(5, 0.20, state)
        assert kelly < 0.15  # Should be 0.20 * 0.5 * hmm_neutral

    def test_elevated_recession_prob_reduces_kelly(self) -> None:
        from sibyl.learning.regime_state import RegimeState
        from sibyl.trading.regime_tactics import RegimeExecutionTactics

        tactics = RegimeExecutionTactics()
        state = RegimeState(recession_prob=0.30)

        _, kelly = tactics.adjust_from_state(5, 0.20, state)
        assert kelly < 0.20  # Should be reduced

    def test_low_recession_prob_no_reduction(self) -> None:
        from sibyl.learning.regime_state import RegimeState
        from sibyl.trading.regime_tactics import RegimeExecutionTactics

        tactics = RegimeExecutionTactics()
        state = RegimeState(recession_prob=0.10)

        _, kelly = tactics.adjust_from_state(5, 0.20, state)
        assert kelly >= 0.15  # No recession-based reduction

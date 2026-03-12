"""Tests for economics prediction model."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.economics.model import EconomicsPredictionModel

_AS_OF = datetime(2024, 2, 15, tzinfo=UTC)


@pytest.fixture
def model():
    return EconomicsPredictionModel()


def _make_macro(
    ff_rate: float = 5.33,
    vix: float = 18.0,
    dxy: float = 104.0,
    y10: float = 4.5,
    y2: float = 4.2,
    n: int = 60,
) -> dict[str, pd.DataFrame]:
    """Create macro data with specified levels."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)
    return {
        "DFF": pd.DataFrame({"timestamp": ts, "value": [ff_rate] * n}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [y10] * n}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [y2] * n}),
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [vix] * n}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [dxy] * n}),
    }


def _make_meta(indicator: str, **extra) -> ContractMetadata:
    """Create economics contract metadata."""
    return ContractMetadata(
        domain="economics",
        contract_type=indicator.lower(),
        raw_id=f"KXTEST-{indicator}",
        extra={"indicator": indicator, **extra},
    )


class TestPredictBasic:
    def test_returns_probability(self, model):
        macro = _make_macro()
        meta = _make_meta("RATE_CUTS")
        prob = model.predict(
            "KXRATECUTCOUNT-26DEC31",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )
        assert 0.0 < prob < 1.0

    def test_predict_full_has_required_fields(self, model):
        macro = _make_macro()
        meta = _make_meta("CPI")
        result = model.predict_full(
            "KXCPI-26FEB",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )

        assert "probability" in result
        assert "confidence" in result
        assert "features" in result
        assert "indicator" in result
        assert "model_type" in result
        assert result["model_type"] == "rule_based"

    def test_probability_clamped(self, model):
        """Probability should always be in [0.02, 0.98]."""
        macro = _make_macro()
        meta = _make_meta("RATE_CUTS")
        result = model.predict_full(
            "KXRATECUTCOUNT-26DEC31",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )

        assert 0.02 <= result["probability"] <= 0.98


class TestRateCutPrediction:
    def test_inverted_yield_curve_increases_cut_prob(self, model):
        """Inverted yield curve (10y < 2y) -> more rate cuts likely."""
        normal = _make_macro(y10=4.5, y2=4.2)
        inverted = _make_macro(y10=3.5, y2=4.5)

        meta = _make_meta("RATE_CUTS")

        prob_normal = model.predict(
            "KXTEST",
            meta,
            macro=normal,
            as_of=_AS_OF,
        )
        prob_inverted = model.predict(
            "KXTEST",
            meta,
            macro=inverted,
            as_of=_AS_OF,
        )

        assert prob_inverted > prob_normal

    def test_high_rate_increases_cut_prob(self, model):
        """High fed funds rate -> more room to cut."""
        high_rate = _make_macro(ff_rate=6.0)
        low_rate = _make_macro(ff_rate=1.5)

        meta = _make_meta("RATE_CUTS")

        prob_high = model.predict(
            "KXTEST",
            meta,
            macro=high_rate,
            as_of=_AS_OF,
        )
        prob_low = model.predict(
            "KXTEST",
            meta,
            macro=low_rate,
            as_of=_AS_OF,
        )

        assert prob_high > prob_low

    def test_high_vix_increases_cut_prob(self, model):
        """High VIX (stress) -> more likely to cut."""
        calm = _make_macro(vix=12.0)
        stressed = _make_macro(vix=35.0)

        meta = _make_meta("RATE_CUTS")

        prob_calm = model.predict(
            "KXTEST",
            meta,
            macro=calm,
            as_of=_AS_OF,
        )
        prob_stressed = model.predict(
            "KXTEST",
            meta,
            macro=stressed,
            as_of=_AS_OF,
        )

        assert prob_stressed > prob_calm


class TestCPIPrediction:
    def test_cpi_returns_valid_probability(self, model):
        macro = _make_macro()
        meta = _make_meta("CPI")
        prob = model.predict(
            "KXCPI-26FEB",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )
        assert 0.02 <= prob <= 0.98

    def test_cpi_direction_inverts(self, model):
        """Below direction should invert probability."""
        macro = _make_macro()

        meta_above = _make_meta("CPI", direction="above")
        meta_below = _make_meta("CPI", direction="below")

        prob_above = model.predict(
            "KXCPI-26FEB-T3",
            meta_above,
            macro=macro,
            as_of=_AS_OF,
        )
        prob_below = model.predict(
            "KXCPI-26FEB-B3",
            meta_below,
            macro=macro,
            as_of=_AS_OF,
        )

        # Above + below should sum to ~1 (before clamping)
        assert abs(prob_above + prob_below - 1.0) < 0.15


class TestGDPPrediction:
    def test_gdp_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("GDP")
        prob = model.predict(
            "KXGDP-26Q1",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )
        assert 0.02 <= prob <= 0.98

    def test_inverted_curve_lowers_gdp_expectation(self, model):
        """Inverted yield curve -> recession risk -> lower GDP."""
        normal = _make_macro(y10=4.5, y2=4.2)
        inverted = _make_macro(y10=3.5, y2=4.5)

        meta = _make_meta("GDP", direction="above")

        prob_normal = model.predict(
            "KXGDP-26Q1",
            meta,
            macro=normal,
            as_of=_AS_OF,
        )
        prob_inverted = model.predict(
            "KXGDP-26Q1",
            meta,
            macro=inverted,
            as_of=_AS_OF,
        )

        assert prob_normal > prob_inverted


class TestPayrollsPrediction:
    def test_payrolls_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("PAYROLLS")
        prob = model.predict(
            "KXPAYROLLS-26FEB",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )
        assert 0.02 <= prob <= 0.98

    def test_high_vix_lowers_payrolls(self, model):
        """High VIX -> economic uncertainty -> weaker labor."""
        calm = _make_macro(vix=12.0)
        stressed = _make_macro(vix=35.0)

        meta = _make_meta("PAYROLLS")

        prob_calm = model.predict(
            "KXTEST",
            meta,
            macro=calm,
            as_of=_AS_OF,
        )
        prob_stressed = model.predict(
            "KXTEST",
            meta,
            macro=stressed,
            as_of=_AS_OF,
        )

        assert prob_calm > prob_stressed


class TestConfidence:
    def test_confidence_bounded(self, model):
        """Confidence should never exceed 0.65 for macro events."""
        macro = _make_macro()
        meta = _make_meta("RATE_CUTS")
        result = model.predict_full(
            "KXTEST",
            meta,
            macro=macro,
            as_of=_AS_OF,
        )

        assert 0.0 <= result["confidence"] <= 0.65

    def test_confidence_scales_with_edge(self, model):
        """Further from 0.5 -> higher confidence."""
        strong_signal = _make_macro(
            ff_rate=6.0,
            y10=3.0,
            y2=5.0,
            vix=35.0,
        )
        meta = _make_meta("RATE_CUTS")
        result = model.predict_full(
            "KXTEST",
            meta,
            macro=strong_signal,
            as_of=_AS_OF,
        )

        assert result["confidence"] > 0.2


class TestFedDecisionPrediction:
    def test_hold_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("FED_DECISION", action="hold", basis_points=0)
        prob = model.predict("KXFEDDECISION-26MAR-H0", meta, macro=macro, as_of=_AS_OF)
        assert 0.02 <= prob <= 0.98

    def test_cut_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("FED_DECISION", action="cut", basis_points=25)
        prob = model.predict("KXFEDDECISION-26MAR-C1", meta, macro=macro, as_of=_AS_OF)
        assert 0.02 <= prob <= 0.98

    def test_hike_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("FED_DECISION", action="hike", basis_points=25)
        prob = model.predict("KXFEDDECISION-26MAR-I1", meta, macro=macro, as_of=_AS_OF)
        assert 0.02 <= prob <= 0.98

    def test_50bp_cut_less_likely_than_25bp(self, model):
        """50bp cut should be less likely than 25bp cut."""
        macro = _make_macro()
        meta_25 = _make_meta("FED_DECISION", action="cut", basis_points=25)
        meta_50 = _make_meta("FED_DECISION", action="cut", basis_points=50)
        prob_25 = model.predict("KXTEST-C1", meta_25, macro=macro, as_of=_AS_OF)
        prob_50 = model.predict("KXTEST-C2", meta_50, macro=macro, as_of=_AS_OF)
        assert prob_25 > prob_50


class TestFedComboPrediction:
    def test_combo_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("FED_COMBO", rate_change=0, dissent_threshold=0)
        prob = model.predict("KXFEDCOMBO-26MAR-0-T0", meta, macro=macro, as_of=_AS_OF)
        assert 0.02 <= prob <= 0.98

    def test_combo_leq_decision(self, model):
        """Joint probability (combo) should be ≤ marginal (decision only)."""
        macro = _make_macro()
        meta_decision = _make_meta("FED_DECISION", action="hold", basis_points=0)
        meta_combo = _make_meta("FED_COMBO", rate_change=0, dissent_threshold=0)
        prob_decision = model.predict("KXTEST-D", meta_decision, macro=macro, as_of=_AS_OF)
        prob_combo = model.predict("KXTEST-C", meta_combo, macro=macro, as_of=_AS_OF)
        assert prob_combo <= prob_decision + 0.01  # Small tolerance for clamp/blend


class TestCPIMaxYoYPrediction:
    def test_returns_valid(self, model):
        macro = _make_macro()
        meta = _make_meta("CPI_MAX_YOY", year=2027, threshold=3.0, direction="above")
        prob = model.predict("KXLCPIMAXYOY-27-P3", meta, macro=macro, as_of=_AS_OF)
        assert 0.02 <= prob <= 0.98

    def test_higher_threshold_lower_prob(self, model):
        """Higher CPI threshold → lower probability of exceeding."""
        macro = _make_macro()
        meta_low = _make_meta("CPI_MAX_YOY", year=2027, threshold=2.0, direction="above")
        meta_high = _make_meta("CPI_MAX_YOY", year=2027, threshold=5.0, direction="above")
        prob_low = model.predict("KXTEST-P2", meta_low, macro=macro, as_of=_AS_OF)
        prob_high = model.predict("KXTEST-P5", meta_high, macro=macro, as_of=_AS_OF)
        assert prob_low > prob_high


class TestNoData:
    def test_no_macro_returns_base_prob(self, model):
        """Without macro data, should return ~0.5 base probability."""
        meta = _make_meta("CPI")
        result = model.predict_full(
            "KXCPI-26FEB",
            meta,
            as_of=_AS_OF,
        )

        assert 0.45 <= result["probability"] <= 0.55

    def test_unknown_indicator(self, model):
        """Unknown indicator should return base probability."""
        meta = _make_meta("UNKNOWN")
        prob = model.predict("KXTEST", meta, as_of=_AS_OF)
        assert 0.45 <= prob <= 0.55

"""Tests for CalibrationAuditor — Brier decomposition, regime identification, ECE."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from sibyl.monitoring.calibration_audit import (
    CalibrationAuditor,
    CalibrationAuditResult,
    get_regime_for_prob,
    load_regime_map,
)

# -------------------------------------------------------------------
# Fixtures
# -------------------------------------------------------------------


@pytest.fixture
def auditor() -> CalibrationAuditor:
    return CalibrationAuditor()


def _make_perfect_preds(n: int = 200) -> tuple[list[float], list[int]]:
    """Create perfectly calibrated predictions: observed rate matches predicted."""
    preds: list[float] = []
    outs: list[int] = []
    for i in range(n):
        p = (i + 0.5) / n
        preds.append(p)
        outs.append(1 if (i % 2 == 0) else 0)
    return preds, outs


def _make_overconfident_preds() -> tuple[list[float], list[int]]:
    """Model predicts high prob but events occur less often."""
    # 50 predictions at ~0.85, but only 30% actually happen
    preds = [0.85] * 50
    outs = [1] * 15 + [0] * 35
    return preds, outs


def _make_underconfident_preds() -> tuple[list[float], list[int]]:
    """Model predicts low prob but events occur more often."""
    # 50 predictions at ~0.15, but 60% actually happen
    preds = [0.15] * 50
    outs = [1] * 30 + [0] * 20
    return preds, outs


# -------------------------------------------------------------------
# TestAuditBasics
# -------------------------------------------------------------------


class TestAuditBasics:
    def test_empty_input(self, auditor: CalibrationAuditor) -> None:
        result = auditor.audit([], [], domain="test")
        assert result.n_total == 0
        assert result.ece == 0.0
        assert result.brier.brier_score == 0.0

    def test_single_prediction(self, auditor: CalibrationAuditor) -> None:
        result = auditor.audit([0.7], [1], domain="test")
        assert result.n_total == 1
        assert len(result.buckets) == 10

    def test_bucket_count_matches_bins(self, auditor: CalibrationAuditor) -> None:
        preds = [0.1, 0.5, 0.9]
        outs = [0, 1, 1]
        result = auditor.audit(preds, outs, bins=5, domain="test")
        assert len(result.buckets) == 5

    def test_all_predictions_in_one_bucket(self, auditor: CalibrationAuditor) -> None:
        preds = [0.75, 0.78, 0.72, 0.79, 0.71]
        outs = [1, 1, 0, 1, 0]
        result = auditor.audit(preds, outs, bins=10, domain="test")
        non_empty = [b for b in result.buckets if b.count > 0]
        assert len(non_empty) == 1
        assert non_empty[0].count == 5


# -------------------------------------------------------------------
# TestBrierDecomposition
# -------------------------------------------------------------------


class TestBrierDecomposition:
    def test_perfectly_calibrated_has_zero_reliability(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """For perfectly calibrated model, reliability should be near zero."""
        # Create predictions where each bucket's mean matches its observed rate
        preds = []
        outs = []
        for bucket_idx in range(10):
            center = (bucket_idx + 0.5) / 10
            n_per = 100
            n_yes = round(center * n_per)
            preds.extend([center] * n_per)
            outs.extend([1] * n_yes + [0] * (n_per - n_yes))

        result = auditor.audit(preds, outs, bins=10, domain="test")
        # Reliability should be very close to zero
        assert result.brier.reliability < 0.005

    def test_brier_decomposition_identity(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """Check that reliability - resolution + uncertainty ≈ brier_score."""
        preds = [0.2, 0.3, 0.7, 0.8, 0.5, 0.6, 0.1, 0.9, 0.4, 0.85]
        outs = [0, 1, 1, 0, 1, 1, 0, 1, 0, 1]
        result = auditor.audit(preds, outs, bins=10, domain="test")
        b = result.brier

        # The decomposition uses binned approximation, so it may differ
        # slightly from the direct Brier score. Check they're in the same
        # ballpark (within 0.1).
        decomp = b.reliability - b.resolution + b.uncertainty
        assert abs(decomp - b.brier_score) < 0.1

    def test_brier_score_range(self, auditor: CalibrationAuditor) -> None:
        """Brier score should be between 0 and 1."""
        preds = [0.5] * 100
        outs = [1] * 50 + [0] * 50
        result = auditor.audit(preds, outs, domain="test")
        assert 0.0 <= result.brier.brier_score <= 1.0

    def test_uncertainty_is_base_rate_entropy(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """Uncertainty should equal o_bar * (1 - o_bar)."""
        preds = [0.5] * 100
        outs = [1] * 40 + [0] * 60  # base rate = 0.4
        result = auditor.audit(preds, outs, domain="test")
        expected = 0.4 * 0.6
        assert abs(result.brier.uncertainty - expected) < 1e-4

    def test_perfect_predictions_brier(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """Perfect predictions (1 when yes, 0 when no) → Brier = 0."""
        preds = [1.0, 0.0, 1.0, 0.0, 1.0]
        outs = [1, 0, 1, 0, 1]
        result = auditor.audit(preds, outs, domain="test")
        assert result.brier.brier_score == 0.0


# -------------------------------------------------------------------
# TestRegimeIdentification
# -------------------------------------------------------------------


class TestRegimeIdentification:
    def test_overconfident_regime(self, auditor: CalibrationAuditor) -> None:
        preds, outs = _make_overconfident_preds()
        result = auditor.audit(preds, outs, bins=10, domain="test")
        # The 0.8-0.9 bucket should be overconfident
        overconfident_buckets = [b for b in result.buckets if b.regime == "overconfident"]
        assert len(overconfident_buckets) > 0

    def test_underconfident_regime(self, auditor: CalibrationAuditor) -> None:
        preds, outs = _make_underconfident_preds()
        result = auditor.audit(preds, outs, bins=10, domain="test")
        # The 0.1-0.2 bucket should be underconfident
        underconfident_buckets = [b for b in result.buckets if b.regime == "underconfident"]
        assert len(underconfident_buckets) > 0

    def test_well_calibrated_regime(self, auditor: CalibrationAuditor) -> None:
        """Predictions matching observed rate should be well_calibrated."""
        preds = [0.50] * 100
        outs = [1] * 50 + [0] * 50
        result = auditor.audit(preds, outs, bins=10, domain="test")
        bucket_50 = next(b for b in result.buckets if b.bin_lo <= 0.5 < b.bin_hi)
        assert bucket_50.regime == "well_calibrated"

    def test_empty_bucket_is_well_calibrated(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """Empty buckets should be classified as well_calibrated."""
        preds = [0.50] * 10
        outs = [1] * 5 + [0] * 5
        result = auditor.audit(preds, outs, bins=10, domain="test")
        empty = [b for b in result.buckets if b.count == 0]
        assert all(b.regime == "well_calibrated" for b in empty)

    def test_regime_tolerance(self, auditor: CalibrationAuditor) -> None:
        """Higher tolerance → more buckets classified as well_calibrated."""
        preds, outs = _make_overconfident_preds()
        strict = auditor.audit(
            preds,
            outs,
            bins=10,
            domain="test",
            regime_tolerance=0.05,
        )
        loose = auditor.audit(
            preds,
            outs,
            bins=10,
            domain="test",
            regime_tolerance=0.90,
        )
        strict_bad = sum(1 for b in strict.buckets if b.regime != "well_calibrated" and b.count > 0)
        loose_bad = sum(1 for b in loose.buckets if b.regime != "well_calibrated" and b.count > 0)
        assert loose_bad <= strict_bad


# -------------------------------------------------------------------
# TestECE
# -------------------------------------------------------------------


class TestECE:
    def test_perfect_calibration_low_ece(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """Perfectly calibrated → ECE close to 0."""
        preds = []
        outs = []
        for i in range(10):
            center = (i + 0.5) / 10
            n_per = 100
            n_yes = round(center * n_per)
            preds.extend([center] * n_per)
            outs.extend([1] * n_yes + [0] * (n_per - n_yes))
        result = auditor.audit(preds, outs, bins=10, domain="test")
        assert result.ece < 0.02

    def test_bad_calibration_high_ece(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        """Model always says 0.9 but events only happen 10% → high ECE."""
        preds = [0.90] * 100
        outs = [1] * 10 + [0] * 90
        result = auditor.audit(preds, outs, bins=10, domain="test")
        assert result.ece > 0.5

    def test_ece_range(self, auditor: CalibrationAuditor) -> None:
        """ECE should be between 0 and 1."""
        preds = [0.5] * 50
        outs = [1] * 25 + [0] * 25
        result = auditor.audit(preds, outs, domain="test")
        assert 0.0 <= result.ece <= 1.0


# -------------------------------------------------------------------
# TestSaveLoad
# -------------------------------------------------------------------


class TestSaveLoad:
    def test_roundtrip(self, auditor: CalibrationAuditor) -> None:
        preds = [0.2, 0.5, 0.8, 0.3, 0.9]
        outs = [0, 1, 1, 0, 1]
        result = auditor.audit(preds, outs, bins=5, domain="crypto")

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "audit.json"
            result.save(path)

            loaded = CalibrationAuditResult.load(path)
            assert loaded.domain == "crypto"
            assert loaded.n_total == 5
            assert loaded.ece == result.ece
            assert len(loaded.buckets) == 5
            assert loaded.brier.brier_score == result.brier.brier_score

    def test_save_creates_parent_dirs(
        self,
        auditor: CalibrationAuditor,
    ) -> None:
        result = auditor.audit([0.5], [1], domain="test")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "nested" / "deep" / "audit.json"
            result.save(path)
            assert path.exists()


# -------------------------------------------------------------------
# TestRegimeGateHelpers
# -------------------------------------------------------------------


class TestRegimeGateHelpers:
    def test_get_regime_for_prob(self) -> None:
        regime_map = {
            "0.00-0.10": "well_calibrated",
            "0.10-0.20": "underconfident",
            "0.80-0.90": "overconfident",
            "0.90-1.00": "well_calibrated",
        }
        assert get_regime_for_prob(0.05, regime_map) == "well_calibrated"
        assert get_regime_for_prob(0.15, regime_map) == "underconfident"
        assert get_regime_for_prob(0.85, regime_map) == "overconfident"
        assert get_regime_for_prob(0.95, regime_map) == "well_calibrated"

    def test_unknown_bucket_defaults_to_well_calibrated(self) -> None:
        regime_map: dict[str, str] = {}
        assert get_regime_for_prob(0.50, regime_map) == "well_calibrated"

    def test_load_regime_map(self, auditor: CalibrationAuditor) -> None:
        preds, outs = _make_overconfident_preds()
        result = auditor.audit(preds, outs, bins=10, domain="test")

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "audit.json"
            result.save(path)

            regime_map = load_regime_map(path)
            assert isinstance(regime_map, dict)
            assert len(regime_map) == 10

    def test_edge_probability_1(self) -> None:
        """Probability of exactly 1.0 should map to last bucket."""
        regime_map = {"0.90-1.00": "overconfident"}
        assert get_regime_for_prob(1.0, regime_map) == "overconfident"

    def test_edge_probability_0(self) -> None:
        """Probability of exactly 0.0 should map to first bucket."""
        regime_map = {"0.00-0.10": "underconfident"}
        assert get_regime_for_prob(0.0, regime_map) == "underconfident"


# -------------------------------------------------------------------
# TestFormatReport
# -------------------------------------------------------------------


class TestFormatReport:
    def test_format_returns_string(self, auditor: CalibrationAuditor) -> None:
        preds = [0.3, 0.7, 0.5]
        outs = [0, 1, 1]
        result = auditor.audit(preds, outs, domain="crypto")
        report = auditor.format_report(result)
        assert isinstance(report, str)
        assert "CRYPTO" in report
        assert "Brier" in report
        assert "Reliability" in report

    def test_format_empty_result(self, auditor: CalibrationAuditor) -> None:
        result = auditor.audit([], [], domain="test")
        report = auditor.format_report(result)
        assert "TEST" in report
        assert "Samples: 0" in report

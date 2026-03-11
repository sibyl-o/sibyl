"""Tests for CreditRegimeDetector — deterministic credit spread gate."""

from __future__ import annotations

import math

import numpy as np
import pytest

from sibyl.learning.credit_regime import (
    REGIME_CAUTION,
    REGIME_RISK_OFF,
    REGIME_RISK_ON,
    CreditRegimeConfig,
    CreditRegimeDetector,
)


@pytest.fixture
def detector() -> CreditRegimeDetector:
    return CreditRegimeDetector()


class TestRegimeClassification:
    def test_risk_on(self, detector: CreditRegimeDetector) -> None:
        result = detector.classify(200.0)
        assert result["credit_regime"] == REGIME_RISK_ON

    def test_caution(self, detector: CreditRegimeDetector) -> None:
        result = detector.classify(400.0)
        assert result["credit_regime"] == REGIME_CAUTION

    def test_risk_off(self, detector: CreditRegimeDetector) -> None:
        result = detector.classify(600.0)
        assert result["credit_regime"] == REGIME_RISK_OFF

    def test_boundary_at_risk_on(self, detector: CreditRegimeDetector) -> None:
        """Exactly 350 bps → caution (>= risk_on_threshold)."""
        result = detector.classify(350.0)
        assert result["credit_regime"] == REGIME_CAUTION

    def test_boundary_at_caution(self, detector: CreditRegimeDetector) -> None:
        """Exactly 500 bps → risk_off (>= caution_threshold)."""
        result = detector.classify(500.0)
        assert result["credit_regime"] == REGIME_RISK_OFF

    def test_just_below_risk_on_threshold(self, detector: CreditRegimeDetector) -> None:
        result = detector.classify(349.9)
        assert result["credit_regime"] == REGIME_RISK_ON


class TestZScore:
    def test_zscore_with_history(self, detector: CreditRegimeDetector) -> None:
        rng = np.random.RandomState(42)
        history = 300.0 + rng.normal(0, 20, 100)
        result = detector.classify(400.0, history=history)
        assert not math.isnan(result["hy_oas_zscore"])
        assert result["hy_oas_zscore"] > 0  # 400 > mean(~300)

    def test_zscore_without_history(self, detector: CreditRegimeDetector) -> None:
        result = detector.classify(400.0, history=None)
        assert math.isnan(result["hy_oas_zscore"])

    def test_zscore_short_history(self, detector: CreditRegimeDetector) -> None:
        """History < 10 → NaN z-score."""
        result = detector.classify(400.0, history=np.array([300.0] * 5))
        assert math.isnan(result["hy_oas_zscore"])

    def test_hy_oas_bps_passthrough(self, detector: CreditRegimeDetector) -> None:
        result = detector.classify(423.5)
        assert result["hy_oas_bps"] == 423.5


class TestConfig:
    def test_defaults(self) -> None:
        cfg = CreditRegimeConfig()
        assert cfg.risk_on_threshold_bps == 350.0
        assert cfg.caution_threshold_bps == 500.0
        assert cfg.zscore_window == 252

    def test_custom_thresholds(self) -> None:
        cfg = CreditRegimeConfig(risk_on_threshold_bps=300.0, caution_threshold_bps=400.0)
        detector = CreditRegimeDetector(config=cfg)
        # 350 is between 300 and 400 → caution
        result = detector.classify(350.0)
        assert result["credit_regime"] == REGIME_CAUTION

    def test_frozen(self) -> None:
        cfg = CreditRegimeConfig()
        with pytest.raises(AttributeError):
            cfg.risk_on_threshold_bps = 100.0  # type: ignore[misc]


class TestConstants:
    def test_values(self) -> None:
        assert REGIME_RISK_ON == 0
        assert REGIME_CAUTION == 1
        assert REGIME_RISK_OFF == 2

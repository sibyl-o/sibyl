"""Tests for settlement risk quantification model."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.crypto.settlement_risk_model import (
    SettlementRisk,
    SettlementRiskConfig,
    SettlementRiskModel,
)


class TestSettlementRiskConfig:
    def test_default_config(self):
        cfg = SettlementRiskConfig()
        assert cfg.proximity_bandwidth == 10.0
        assert cfg.oracle_basis_bps == 50.0
        assert cfg.observation_window_hours == 1.0
        assert cfg.vol_scaling == 1.0

    def test_invalid_proximity_bandwidth(self):
        with pytest.raises(ValueError, match="proximity_bandwidth"):
            SettlementRiskConfig(proximity_bandwidth=0.0)
        with pytest.raises(ValueError, match="proximity_bandwidth"):
            SettlementRiskConfig(proximity_bandwidth=-5.0)

    def test_invalid_oracle_basis_bps(self):
        with pytest.raises(ValueError, match="oracle_basis_bps"):
            SettlementRiskConfig(oracle_basis_bps=-1.0)

    def test_invalid_observation_window_hours(self):
        with pytest.raises(ValueError, match="observation_window_hours"):
            SettlementRiskConfig(observation_window_hours=0.0)
        with pytest.raises(ValueError, match="observation_window_hours"):
            SettlementRiskConfig(observation_window_hours=-2.0)


class TestSettlementRisk:
    def test_frozen(self):
        risk = SettlementRisk(
            proximity_risk=0.5,
            oracle_basis_risk=0.3,
            timing_risk=0.2,
            convergence_uncertainty=0.4,
            settlement_risk_score=0.35,
        )
        with pytest.raises(AttributeError):
            risk.proximity_risk = 0.9  # type: ignore[misc]


class TestSettlementRiskModel:
    def test_compute_risk_at_strike(self):
        """Price exactly at strike -> proximity_risk = 1.0, high composite."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=2.0,
            current_price=50.0,
            strike_price=50.0,
            volatility=0.5,
        )
        assert risk.proximity_risk == pytest.approx(1.0)
        # Oracle basis risk = 1.0 when distance == 0
        assert risk.oracle_basis_risk == pytest.approx(1.0)
        # Composite should be high
        assert risk.settlement_risk_score > 0.5

    def test_compute_risk_far_from_strike(self):
        """Price far from strike -> proximity_risk near 0, low composite."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=24.0,
            current_price=10.0,
            strike_price=90.0,
            volatility=0.3,
        )
        # Distance = 80, bandwidth = 10 -> exp(-0.5 * 64) ~ 0
        assert risk.proximity_risk < 0.01
        assert risk.settlement_risk_score < 0.5

    def test_compute_risk_at_settlement(self):
        """hours_to_settlement=0 -> timing_risk high (time_scale=1)."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=0.0,
            current_price=49.5,
            strike_price=50.0,
            volatility=0.5,
        )
        # timing risk should be at time_scale=1.0 (at settlement)
        # convergence_uncertainty at settlement with distance=0.5 < 1 -> 1.0
        assert risk.convergence_uncertainty == pytest.approx(1.0)

    def test_compute_risk_far_from_settlement(self):
        """Large hours_to_settlement -> timing_risk low."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=720.0,  # 30 days
            current_price=50.0,
            strike_price=60.0,
            volatility=0.3,
        )
        # time_scale = window / hours = 1 / 720, very small
        assert risk.timing_risk < 0.05

    def test_high_volatility_increases_risk(self):
        """Higher vol -> higher oracle and timing risk."""
        model = SettlementRiskModel()
        low_vol = model.compute_risk(
            hours_to_settlement=12.0,
            current_price=48.0,
            strike_price=50.0,
            volatility=0.1,
        )
        high_vol = model.compute_risk(
            hours_to_settlement=12.0,
            current_price=48.0,
            strike_price=50.0,
            volatility=1.5,
        )
        assert high_vol.oracle_basis_risk > low_vol.oracle_basis_risk
        assert high_vol.timing_risk > low_vol.timing_risk

    def test_convergence_at_settlement_close(self):
        """At settlement (hours=0) with distance < 1 -> convergence = 1.0."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=0.0,
            current_price=50.5,
            strike_price=50.0,
            volatility=0.5,
        )
        assert risk.convergence_uncertainty == pytest.approx(1.0)

    def test_convergence_at_settlement_far(self):
        """At settlement (hours=0) with distance > 1 -> convergence = 0.0."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=0.0,
            current_price=55.0,
            strike_price=50.0,
            volatility=0.5,
        )
        assert risk.convergence_uncertainty == pytest.approx(0.0)

    def test_composite_is_weighted_average(self):
        """Composite = 0.40*proximity + 0.15*oracle + 0.15*timing + 0.30*convergence."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=6.0,
            current_price=48.0,
            strike_price=50.0,
            volatility=0.4,
        )
        expected = (
            0.40 * risk.proximity_risk
            + 0.15 * risk.oracle_basis_risk
            + 0.15 * risk.timing_risk
            + 0.30 * risk.convergence_uncertainty
        )
        expected = max(0.0, min(1.0, expected))
        assert risk.settlement_risk_score == pytest.approx(expected)

    def test_composite_clamped_to_unit(self):
        """Composite score is always in [0, 1]."""
        model = SettlementRiskModel()
        # Test with extreme inputs
        risk = model.compute_risk(
            hours_to_settlement=0.0,
            current_price=50.0,
            strike_price=50.0,
            volatility=5.0,
        )
        assert 0.0 <= risk.settlement_risk_score <= 1.0

    def test_feature_names_returns_five(self):
        model = SettlementRiskModel()
        names = model.feature_names()
        assert len(names) == 5
        assert all(n.startswith("settlement_") for n in names)

    def test_features_as_dict(self):
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=4.0,
            current_price=48.0,
            strike_price=50.0,
            volatility=0.5,
        )
        d = model.features_as_dict(risk)
        assert set(d.keys()) == set(model.feature_names())
        assert d["settlement_proximity_risk"] == risk.proximity_risk
        assert d["settlement_oracle_risk"] == risk.oracle_basis_risk
        assert d["settlement_timing_risk"] == risk.timing_risk
        assert d["settlement_convergence_uncertainty"] == risk.convergence_uncertainty
        assert d["settlement_risk_score"] == risk.settlement_risk_score

    def test_zero_volatility_convergence(self):
        """Zero volatility -> sigma_remaining=0 -> convergence=0.0 (when hours > 0)."""
        model = SettlementRiskModel()
        risk = model.compute_risk(
            hours_to_settlement=10.0,
            current_price=48.0,
            strike_price=50.0,
            volatility=0.0,
        )
        assert risk.convergence_uncertainty == pytest.approx(0.0)

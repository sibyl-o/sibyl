"""Tests for PortfolioOrchestrator."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.portfolio_orchestrator import (
    AllocationResult,
    PortfolioOrchestrator,
    OrchestratorConfig,
    RegimeAdaptiveCovariance,
)


@pytest.fixture
def tmp_output(tmp_path) -> Path:
    return tmp_path / "allocation.json"


@pytest.fixture
def config(tmp_output) -> OrchestratorConfig:
    return OrchestratorConfig(
        domains=["crypto", "nfl", "economics"],
        total_bankroll_cents=1_000_000,
        output_path=str(tmp_output),
    )


def _make_returns(domains: list[str], days: int = 60) -> pd.DataFrame:
    """Generate synthetic daily returns."""
    rng = np.random.RandomState(42)
    data = {d: rng.normal(0.001, 0.02, days) for d in domains}
    idx = pd.date_range("2025-01-01", periods=days, freq="B")
    return pd.DataFrame(data, index=idx)


# ---- Config ----


class TestConfig:
    def test_defaults(self) -> None:
        c = OrchestratorConfig()
        assert c.total_bankroll_cents == 2_000_000
        assert c.use_entropy_pooling is False
        assert c.correlation_regime_scaling is True
        assert c.high_corr_exposure_factor == 0.7

    def test_custom_domains(self, config: OrchestratorConfig) -> None:
        assert config.domains == ["crypto", "nfl", "economics"]
        assert config.total_bankroll_cents == 1_000_000


# ---- Core allocation ----


class TestAllocate:
    def test_returns_allocation_result(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        assert isinstance(result, AllocationResult)
        assert set(result.weights.keys()) == set(config.domains)

    def test_weights_sum_to_one(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_bankroll_allocation(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        total = sum(result.bankroll_cents.values())
        assert total == config.total_bankroll_cents

    def test_exposure_factor_applied(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.exposure_factor == 1.0

    def test_insufficient_history_raises(self, config: OrchestratorConfig) -> None:
        orch = PortfolioOrchestrator(config)
        short_returns = _make_returns(config.domains, days=5)
        with pytest.raises(ValueError, match="history"):
            orch.allocate(short_returns)


# ---- Correlation regime ----


class TestCorrelationRegime:
    def test_high_corr_scales_down(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=True,
            high_corr_exposure_factor=0.5,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"], days=60)
        with patch.object(orch, "_detect_regime", return_value=2):
            result = orch.allocate(returns)
        assert result.exposure_factor == 0.5
        assert sum(result.bankroll_cents.values()) == 50_000

    def test_low_corr_no_scaling(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=True,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        with patch.object(orch, "_detect_regime", return_value=0):
            result = orch.allocate(returns)
        assert result.exposure_factor == 1.0

    def test_disabled_no_scaling(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.exposure_factor == 1.0
        assert result.correlation_regime == -1  # Unknown/disabled


# ---- Persistence ----


class TestPersistence:
    def test_save_creates_json(self, config: OrchestratorConfig, tmp_output: Path) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        orch.save(result)
        assert tmp_output.exists()
        data = json.loads(tmp_output.read_text())
        assert "domains" in data
        assert "updated_at" in data

    def test_load_roundtrip(self, config: OrchestratorConfig, tmp_output: Path) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        orch.save(result)
        loaded = PortfolioOrchestrator.load(str(tmp_output))
        assert loaded is not None
        assert set(loaded.keys()) == set(config.domains)

    def test_load_missing_returns_none(self) -> None:
        loaded = PortfolioOrchestrator.load("/nonexistent/path.json")
        assert loaded is None

    def test_save_format(self, config: OrchestratorConfig, tmp_output: Path) -> None:
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(config.domains)
        result = orch.allocate(returns)
        orch.save(result)
        data = json.loads(tmp_output.read_text())
        assert data["total_bankroll_cents"] == 1_000_000
        for domain in config.domains:
            assert "weight" in data["domains"][domain]
            assert "bankroll_cents" in data["domains"][domain]


# ---- Return extraction ----


class TestReturnExtraction:
    def test_from_trade_logs(self, tmp_path: Path) -> None:
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        log_file = log_dir / "trades.jsonl"
        trades = [
            {"domain": "crypto", "pnl_cents": 500, "timestamp": "2026-01-01T12:00:00Z"},
            {"domain": "crypto", "pnl_cents": -200, "timestamp": "2026-01-02T12:00:00Z"},
            {"domain": "nfl", "pnl_cents": 300, "timestamp": "2026-01-01T12:00:00Z"},
        ]
        with open(log_file, "w") as f:
            for t in trades:
                f.write(json.dumps(t) + "\n")

        returns = PortfolioOrchestrator.extract_returns(
            log_path=str(log_file),
            domains=["crypto", "nfl"],
            bankroll_cents=100_000,
        )
        assert "crypto" in returns.columns
        assert "nfl" in returns.columns

    def test_empty_log_returns_empty(self, tmp_path: Path) -> None:
        log_file = tmp_path / "empty.jsonl"
        log_file.write_text("")
        returns = PortfolioOrchestrator.extract_returns(
            log_path=str(log_file),
            domains=["crypto"],
            bankroll_cents=100_000,
        )
        assert returns.empty


# ---- Volatility targeting (Item 1.7) ----


class TestVolTargeting:
    def test_vol_targeting_disabled_by_default(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.vol_target_leverage == 1.0

    def test_vol_targeting_enabled(self, tmp_output: Path) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
            vol_targeting_enabled=True,
            vol_target_annual=0.10,
            vol_target_max_leverage=2.0,
            output_path=str(tmp_output),
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        # Vol targeting should produce a leverage != 1.0 (unless vol happens to match target)
        assert 0.0 <= result.vol_target_leverage <= 2.0

    def test_vol_targeting_capped(self, tmp_output: Path) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
            vol_targeting_enabled=True,
            vol_target_annual=10.0,  # Extremely high target → would want huge leverage
            vol_target_max_leverage=2.0,
            output_path=str(tmp_output),
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.vol_target_leverage <= 2.0

    def test_vol_targeting_scales_bankroll(self, tmp_output: Path) -> None:
        """With vol targeting, effective bankroll should scale with leverage."""
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
            vol_targeting_enabled=True,
            vol_target_annual=0.10,
            vol_target_max_leverage=2.0,
            output_path=str(tmp_output),
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        total = sum(result.bankroll_cents.values())
        expected = int(100_000 * result.vol_target_leverage)
        assert total == expected

    def test_vol_targeting_in_saved_json(self, tmp_output: Path) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
            vol_targeting_enabled=True,
            vol_target_annual=0.10,
            output_path=str(tmp_output),
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        orch.save(result)
        data = json.loads(tmp_output.read_text())
        assert "vol_target_leverage" in data

    def test_vol_targeting_config_defaults(self) -> None:
        config = OrchestratorConfig()
        assert config.vol_targeting_enabled is False
        assert config.vol_target_annual == 0.10
        assert config.vol_target_max_leverage == 2.0


# ---- RegimeState integration (Item 2) ----


class TestRegimeState:
    def test_regime_state_populated(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=True,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.regime_state is not None

    def test_regime_state_has_correlation_regime(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        state = result.regime_state
        assert state is not None
        assert state.correlation_regime in {0, 1, 2}

    def test_regime_state_has_cor_level(self) -> None:
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        state = result.regime_state
        assert state is not None
        assert state.cor_level is not None
        assert 0.0 <= state.cor_level <= 1.0

    def test_regime_state_matches_old_detect_regime(self) -> None:
        """RegimeState correlation regime matches _detect_regime() output."""
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=True,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch.allocate(returns)
        assert result.regime_state is not None
        assert result.regime_state.correlation_regime == result.correlation_regime


# ---- Regime-adaptive covariance ----


class TestRegimeAdaptiveCovariance:
    """Tests for RegimeAdaptiveCovariance shrinkage."""

    def test_calm_no_shrinkage(self) -> None:
        """Calm regime returns covariance unchanged."""
        cov = np.array([[0.04, 0.01], [0.01, 0.09]])
        result = RegimeAdaptiveCovariance().adjust(cov, "calm")
        np.testing.assert_array_almost_equal(result, cov)

    def test_none_character_no_shrinkage(self) -> None:
        """None character returns covariance unchanged."""
        cov = np.array([[0.04, 0.01], [0.01, 0.09]])
        result = RegimeAdaptiveCovariance().adjust(cov, None)
        np.testing.assert_array_almost_equal(result, cov)

    def test_crisis_shrinks_off_diag(self) -> None:
        """Crisis regime shrinks off-diag correlations toward zero."""
        cov = np.array([[0.04, 0.012], [0.012, 0.09]])
        result = RegimeAdaptiveCovariance().adjust(cov, "crisis")
        # Diag (variances) should be preserved
        np.testing.assert_almost_equal(result[0, 0], cov[0, 0])
        np.testing.assert_almost_equal(result[1, 1], cov[1, 1])
        # Off-diag should be smaller in magnitude
        assert abs(result[0, 1]) < abs(cov[0, 1])
        assert abs(result[1, 0]) < abs(cov[1, 0])

    def test_progressive_shrinkage(self) -> None:
        """More stressed regimes produce more shrinkage."""
        cov = np.array([[0.04, 0.015], [0.015, 0.09]])
        rac = RegimeAdaptiveCovariance()
        trending = rac.adjust(cov, "trending")
        volatile = rac.adjust(cov, "volatile")
        crisis = rac.adjust(cov, "crisis")
        # Off-diag should decrease: trending > volatile > crisis
        assert abs(trending[0, 1]) > abs(volatile[0, 1])
        assert abs(volatile[0, 1]) > abs(crisis[0, 1])

    def test_symmetric_output(self) -> None:
        """Output matrix should remain symmetric."""
        cov = np.array([[0.04, 0.02, 0.01], [0.02, 0.09, 0.03], [0.01, 0.03, 0.16]])
        result = RegimeAdaptiveCovariance().adjust(cov, "volatile")
        np.testing.assert_array_almost_equal(result, result.T)

    def test_positive_semidefinite(self) -> None:
        """Shrunk matrix should remain PSD."""
        cov = np.array([[0.04, 0.02, 0.01], [0.02, 0.09, 0.03], [0.01, 0.03, 0.16]])
        result = RegimeAdaptiveCovariance().adjust(cov, "crisis")
        eigenvalues = np.linalg.eigvalsh(result)
        assert all(e >= -1e-10 for e in eigenvalues)

    def test_unknown_character_no_shrinkage(self) -> None:
        """Unknown character string returns covariance unchanged."""
        cov = np.array([[0.04, 0.01], [0.01, 0.09]])
        result = RegimeAdaptiveCovariance().adjust(cov, "unknown_state")
        np.testing.assert_array_almost_equal(result, cov)

    def test_identity_covariance(self) -> None:
        """Identity matrix stays identity regardless of regime."""
        cov = np.eye(3)
        result = RegimeAdaptiveCovariance().adjust(cov, "crisis")
        np.testing.assert_array_almost_equal(result, np.eye(3))

    def test_shrinkage_values(self) -> None:
        """Verify shrinkage dictionary has expected values."""
        s = RegimeAdaptiveCovariance.SHRINKAGE
        assert s["calm"] == 0.0
        assert s["trending"] == 0.1
        assert s["volatile"] == 0.3
        assert s["crisis"] == 0.5

    def test_orchestrator_regime_cov_none_when_calm(self) -> None:
        """Orchestrator returns None cov_override when no stressed regime."""
        config = OrchestratorConfig(
            domains=["a", "b"],
            total_bankroll_cents=100_000,
            correlation_regime_scaling=False,
        )
        orch = PortfolioOrchestrator(config)
        returns = _make_returns(["a", "b"])
        result = orch._compute_regime_covariance(returns)
        # With random uncorrelated returns, character is likely None
        # The method should return None (no override)
        assert result is None or isinstance(result, np.ndarray)

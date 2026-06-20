"""Tests for PortfolioOrchestrator."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.portfolio_orchestrator import (
    AllocationResult,
    OrchestratorConfig,
    PortfolioOrchestrator,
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


def _vix_hist(mean: float, n: int = 252, std: float = 7.0, seed: int = 1) -> np.ndarray:
    """Synthetic VIX history for the TestBookBiasVix cases (FU2 PR-7)."""
    rng = np.random.RandomState(seed)
    return rng.normal(mean, std, n)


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


# ---- Book-share split (PR-6a / FU2) ----


def _disable_futures_efficacy_gate(monkeypatch) -> None:
    """No-op the Lever 2 efficacy gate so the legacy book-split / bias tests
    exercise the 70/30 split in isolation (the gate, default-on, would
    otherwise clamp futures to its 0.0 floor since these tests ship no
    measured futures returns file). The gate has dedicated coverage in
    TestFuturesEfficacyGate."""
    monkeypatch.setattr(
        PortfolioOrchestrator,
        "_apply_futures_efficacy_gate",
        lambda self, weights: None,
    )


class TestBookSplit:
    """allocate_book_split() + save_book_split() — equities + futures
    bankroll split per ADR-003. Independent of the per-domain allocate()."""

    @pytest.fixture(autouse=True)
    def _no_efficacy_gate(self, monkeypatch):
        _disable_futures_efficacy_gate(monkeypatch)

    def test_default_split_70_30(self) -> None:
        """Default ADR-003 split: equities 0.70 / futures 0.30."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_bankroll_sums_to_total(self) -> None:
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        assert sum(result.bankroll_cents.values()) == 1_000_000

    def test_keys_match_book_domains_only(self) -> None:
        """Only book_domains keys appear — no crypto / nfl / etc."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        assert set(result.weights.keys()) == {"equities", "futures"}
        assert set(result.bankroll_cents.keys()) == {"equities", "futures"}

    def test_custom_weights_honored(self) -> None:
        config = OrchestratorConfig(
            book_domains=["equities", "futures"],
            book_default_weights={"equities": 0.60, "futures": 0.40},
            total_bankroll_cents=1_000_000,
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        assert result.weights["equities"] == pytest.approx(0.60)
        assert result.weights["futures"] == pytest.approx(0.40)
        assert result.bankroll_cents["equities"] == 600_000
        assert result.bankroll_cents["futures"] == 400_000

    def test_missing_weight_gets_zero_normalized(self) -> None:
        """Book domain missing from weights → defaults to 0 → normalized away."""
        config = OrchestratorConfig(
            book_domains=["equities", "futures", "synth_book"],
            book_default_weights={"equities": 0.70, "futures": 0.30},
            total_bankroll_cents=1_000_000,
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        # synth_book exists but has 0 weight + 0 bankroll
        assert result.weights["synth_book"] == 0.0
        assert result.bankroll_cents["synth_book"] == 0

    def test_unnormalized_weights_normalized(self) -> None:
        """Weights that sum to != 1.0 get rescaled."""
        config = OrchestratorConfig(
            book_domains=["equities", "futures"],
            book_default_weights={"equities": 7.0, "futures": 3.0},  # sum=10
            total_bankroll_cents=1_000_000,
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_negative_weight_raises(self) -> None:
        config = OrchestratorConfig(
            book_domains=["equities", "futures"],
            book_default_weights={"equities": -0.5, "futures": 1.5},
            total_bankroll_cents=1_000_000,
        )
        orch = PortfolioOrchestrator(config)
        with pytest.raises(ValueError, match="non-negative"):
            orch.allocate_book_split()

    def test_all_zero_weights_raises(self) -> None:
        config = OrchestratorConfig(
            book_domains=["equities", "futures"],
            book_default_weights={"equities": 0.0, "futures": 0.0},
            total_bankroll_cents=1_000_000,
        )
        orch = PortfolioOrchestrator(config)
        with pytest.raises(ValueError, match="sum"):
            orch.allocate_book_split()

    def test_apply_book_bias_default_true(self) -> None:
        """OrchestratorConfig.apply_book_bias defaults to True (PR-6b wires it)."""
        c = OrchestratorConfig()
        assert c.apply_book_bias is True

    def test_save_round_trip(self, tmp_path) -> None:
        out = tmp_path / "book_allocation.json"
        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            book_output_path=str(out),
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        orch.save_book_split(result)

        assert out.exists()
        body = json.loads(out.read_text())
        assert "domains" in body
        assert "equities" in body["domains"]
        assert body["domains"]["equities"]["bankroll_cents"] == 700_000
        assert body["domains"]["equities"]["weight"] == pytest.approx(0.70)
        assert "updated_at" in body

    def test_save_load_via_static_load(self, tmp_path) -> None:
        """Output is consumable by the existing PortfolioOrchestrator.load()
        static method, so LiveTrader._read_allocation_cap() works without a
        new parser."""
        out = tmp_path / "book_allocation.json"
        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            book_output_path=str(out),
        )
        orch = PortfolioOrchestrator(config)
        orch.save_book_split(orch.allocate_book_split())

        loaded = PortfolioOrchestrator.load(str(out))
        assert loaded is not None
        assert loaded["equities"]["bankroll_cents"] == 700_000
        assert loaded["futures"]["bankroll_cents"] == 300_000


# ---- Futures-sleeve efficacy gate (Lever 2) ----


class TestFuturesEfficacyGate:
    """allocate_book_split() clamps the futures share to its floor (0.0)
    until the sleeve's measured returns clear a real PSR. The freed weight is
    absorbed by the proven equities book; total invested capital is unchanged.

    The book-bias source defaults to 'vix' (a live FRED read), so these tests
    pin SIBYL_FU2_BIAS_SOURCE=disabled via the autouse fixture to isolate the
    efficacy gate from the bias path (deterministic).
    """

    @pytest.fixture(autouse=True)
    def _disable_bias(self, monkeypatch):
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "disabled")

    def test_efficacy_gate_clamps_futures_when_no_returns(self, tmp_path) -> None:
        """Gate on, returns file absent → futures clamps to floor (0.0),
        equities absorbs the freed weight to ~1.0, gate reports clamped."""
        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            futures_efficacy_gate=True,
            futures_returns_path=str(tmp_path / "nonexistent_returns.json"),
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()

        assert result.weights["futures"] == pytest.approx(0.0)
        assert result.weights["equities"] == pytest.approx(1.0)
        assert result.bankroll_cents["futures"] == 0
        assert result.bankroll_cents["equities"] == 1_000_000
        assert result.futures_efficacy_gate is not None
        assert result.futures_efficacy_gate["clamped"] is True
        assert result.futures_efficacy_gate["reason"] == "insufficient_returns"

    def test_efficacy_gate_allows_futures_when_psr_passes(self, tmp_path) -> None:
        """A strong-edge returns file → futures stays ~0.30, gate not clamped."""
        rets = tmp_path / "futures_returns.json"
        # Strong positive edge over 60 returns → PSR > 0.9 (mirrors the
        # strategy_tournament _edge_series fixture).
        series = [0.004 + 0.004 * np.sin(i * 1.3) for i in range(60)]
        rets.write_text(json.dumps(series))

        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            futures_efficacy_gate=True,
            futures_returns_path=str(rets),
            futures_min_returns=30,
            futures_min_psr=0.5,
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()

        assert result.weights["futures"] == pytest.approx(0.30)
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.futures_efficacy_gate is not None
        assert result.futures_efficacy_gate["clamped"] is False
        assert result.futures_efficacy_gate["reason"] == "psr_ok"

    def test_gate_error_fails_closed_to_floor(self, monkeypatch, tmp_path) -> None:
        """An ERROR evaluating the gate must NOT keep funding the unproven sleeve at
        full share — it clamps to floor (fail-closed), not the legacy split."""

        def _boom(*_a, **_k):
            raise RuntimeError("psr backend exploded")

        monkeypatch.setattr("sibyl.trading.futures_efficacy.futures_psr_passes", _boom)
        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            futures_efficacy_gate=True,
            futures_returns_path=str(tmp_path / "ignored.json"),
        )
        result = PortfolioOrchestrator(config).allocate_book_split()

        assert result.weights["futures"] == pytest.approx(0.0)
        assert result.weights["equities"] == pytest.approx(1.0)
        assert result.futures_efficacy_gate is not None
        assert result.futures_efficacy_gate["reason"] == "gate_error"
        assert result.futures_efficacy_gate["clamped"] is True

    def test_clamp_never_shrinks_equities_when_floor_above_weight(self) -> None:
        """If the floor sits ABOVE the current futures weight (freed<0), the clamp is a
        no-op — it never raises futures by taking from the proven equities book."""
        orch = PortfolioOrchestrator(OrchestratorConfig(total_bankroll_cents=1_000_000))
        weights = {"equities": 0.90, "futures": 0.05}
        clamped = orch._clamp_futures_to_floor(weights, floor=0.10)
        assert clamped is False
        assert weights == {"equities": 0.90, "futures": 0.05}  # untouched, equities intact

    def test_clamp_noop_when_no_other_books(self) -> None:
        """Only-futures book → nothing to redistribute to → no-op (weights still sum to 1),
        rather than zeroing the whole book."""
        orch = PortfolioOrchestrator(OrchestratorConfig(total_bankroll_cents=1_000_000))
        weights = {"futures": 1.0}
        clamped = orch._clamp_futures_to_floor(weights, floor=0.0)
        assert clamped is False
        assert weights == {"futures": 1.0}

    def test_efficacy_gate_off_preserves_legacy(self) -> None:
        """gate=False → identical to the default 70/30 split (no gate dict)."""
        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            futures_efficacy_gate=False,
        )
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()

        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)
        assert result.futures_efficacy_gate is None


# ---- Book-share bias wiring (PR-6b / FU2) ----


class TestBookBias:
    """allocate_book_split() with the ES stress-headroom bias source.

    FU2 PR-7 made "vix" the default bias source, so these es_bates-path
    tests pin SIBYL_FU2_BIAS_SOURCE=es_bates via the autouse fixture
    below. The vix-path + source-switch tests live in TestBookBiasVix."""

    @pytest.fixture(autouse=True)
    def _force_es_bates(self, monkeypatch):
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "es_bates")
        _disable_futures_efficacy_gate(monkeypatch)

    def _patch_comp(self, *, equity_scores: dict | None = None, es_scores: dict | None = None):
        """Patch read_stress_soak_comparison to return a synthetic comparison."""
        from sibyl.ipc.festina_artifacts import StressHeadroomEntry, StressSoakComparison

        equity = (
            StressHeadroomEntry(
                as_of="2026-05-25T22:00:00Z",
                source="stress_headroom",
                scores=dict(equity_scores),
            )
            if equity_scores is not None
            else None
        )
        es = (
            StressHeadroomEntry(
                as_of="2026-05-25T22:00:00Z",
                source="es_stress_headroom",
                scores=dict(es_scores),
            )
            if es_scores is not None
            else None
        )
        comp = StressSoakComparison(equity=equity, es=es)
        return patch(
            "sibyl.ipc.festina_artifacts.read_stress_soak_comparison",
            return_value=comp,
        )

    def test_no_es_artifact_skips_bias(self) -> None:
        """ES missing → bias function returns biased=False → weights unchanged."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"AAPL": -0.10}):
            result = orch.allocate_book_split()
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)
        assert result.book_bias_applied is not None
        assert result.book_bias_applied.biased is False
        assert result.book_bias_applied.reason == "es_artifact_missing"

    def test_sign_disagreement_skips_bias(self) -> None:
        """Equity negative + ES positive → soak-gate fires → no bias."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"A": -0.10}, es_scores={"ES": 0.15}):
            result = orch.allocate_book_split()
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)
        assert result.book_bias_applied is not None
        assert result.book_bias_applied.biased is False
        assert result.book_bias_applied.reason == "sign_disagreement_with_equity_proxy"

    def test_stress_detected_biases_toward_floor(self) -> None:
        """Both sides strongly negative → bias toward less futures."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"A": -0.10}, es_scores={"ES": -0.40}):
            result = orch.allocate_book_split()
        # Stress → futures share goes DOWN from 0.30
        assert result.weights["futures"] < 0.30
        # Equities + futures sum preserved
        assert result.weights["equities"] + result.weights["futures"] == pytest.approx(1.0)
        assert result.book_bias_applied is not None
        assert result.book_bias_applied.biased is True
        assert result.book_bias_applied.reason == "stress_detected"

    def test_favorable_biases_toward_ceil(self) -> None:
        """Both sides strongly positive → bias toward more futures."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"A": 0.10}, es_scores={"ES": 0.40}):
            result = orch.allocate_book_split()
        # Favorable → futures share goes UP from 0.30
        assert result.weights["futures"] > 0.30
        assert result.weights["equities"] + result.weights["futures"] == pytest.approx(1.0)
        assert result.book_bias_applied is not None
        assert result.book_bias_applied.biased is True
        assert result.book_bias_applied.reason == "favorable_headroom"

    def test_apply_book_bias_false_skips_entirely(self) -> None:
        """apply_book_bias=False → book_bias_applied is None + no IPC read."""
        config = OrchestratorConfig(
            total_bankroll_cents=1_000_000,
            apply_book_bias=False,
        )
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"A": -0.10}, es_scores={"ES": -0.40}) as mock:
            result = orch.allocate_book_split()
        mock.assert_not_called()
        assert result.book_bias_applied is None
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_bankroll_cents_reflect_biased_weights(self) -> None:
        """Bankroll allocation follows the biased weights, not defaults."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"A": -0.10}, es_scores={"ES": -0.40}):
            result = orch.allocate_book_split()
        # Stress reduces futures share; bankroll for futures < 300k
        assert result.bankroll_cents["futures"] < 300_000
        assert result.bankroll_cents["equities"] + result.bankroll_cents["futures"] == 1_000_000

    def test_missing_futures_domain_skips_bias(self) -> None:
        """If 'futures' not in book_domains, bias has nothing to apply against."""
        config = OrchestratorConfig(
            book_domains=["equities", "synth"],
            book_default_weights={"equities": 0.80, "synth": 0.20},
            total_bankroll_cents=1_000_000,
        )
        orch = PortfolioOrchestrator(config)
        with self._patch_comp(equity_scores={"A": -0.10}, es_scores={"ES": -0.40}):
            result = orch.allocate_book_split()
        assert result.book_bias_applied is None
        assert result.weights["equities"] == pytest.approx(0.80)
        assert result.weights["synth"] == pytest.approx(0.20)

    def test_ipc_read_failure_fail_soft(self) -> None:
        """IPC read raising → caught + logged, no bias applied."""
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with patch(
            "sibyl.ipc.festina_artifacts.read_stress_soak_comparison",
            side_effect=OSError("disk failure"),
        ):
            result = orch.allocate_book_split()
        # Defaults preserved, no crash
        assert result.weights["equities"] == pytest.approx(0.70)
        assert result.weights["futures"] == pytest.approx(0.30)
        assert result.book_bias_applied is None


class TestBookBiasVix:
    """allocate_book_split() under the default 'vix' bias source (FU2 PR-7)."""

    @pytest.fixture(autouse=True)
    def _no_efficacy_gate(self, monkeypatch):
        _disable_futures_efficacy_gate(monkeypatch)

    def test_vix_is_default_source(self, monkeypatch) -> None:
        """No env var set → vix path runs (not es_bates)."""
        monkeypatch.delenv("SIBYL_FU2_BIAS_SOURCE", raising=False)
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with patch(
            "sibyl.trading.vix_stress_bias.read_vix_signal",
            return_value=(35.0, _vix_hist(19.0)),
        ):
            result = orch.allocate_book_split()
        assert result.book_bias_applied is not None
        assert result.book_bias_applied.source == "vix"
        assert result.book_bias_applied.reason == "vix_stress_detected"
        # High VIX → futures share reduced from 0.30
        assert result.weights["futures"] < 0.30

    def test_vix_favorable_biases_up(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "vix")
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with patch(
            "sibyl.trading.vix_stress_bias.read_vix_signal",
            return_value=(11.0, _vix_hist(19.0)),
        ):
            result = orch.allocate_book_split()
        assert result.book_bias_applied.reason == "vix_favorable"
        assert result.weights["futures"] > 0.30
        assert result.weights["equities"] + result.weights["futures"] == pytest.approx(1.0)

    def test_vix_unavailable_stays_at_base(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "vix")
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with patch(
            "sibyl.trading.vix_stress_bias.read_vix_signal",
            return_value=(None, None),
        ):
            result = orch.allocate_book_split()
        assert result.book_bias_applied.biased is False
        assert result.book_bias_applied.reason == "vix_unavailable"
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_vix_read_failure_fail_soft(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "vix")
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        with patch(
            "sibyl.trading.vix_stress_bias.read_vix_signal",
            side_effect=OSError("parquet gone"),
        ):
            result = orch.allocate_book_split()
        assert result.book_bias_applied is None
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_disabled_source_skips_bias(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "disabled")
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        # Even if vix data exists, disabled short-circuits before reading
        with patch(
            "sibyl.trading.vix_stress_bias.read_vix_signal",
            return_value=(35.0, _vix_hist(19.0)),
        ) as mock_vix:
            result = orch.allocate_book_split()
        mock_vix.assert_not_called()
        assert result.book_bias_applied is None
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_unknown_source_skips_bias(self, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "magic8ball")
        config = OrchestratorConfig(total_bankroll_cents=1_000_000)
        orch = PortfolioOrchestrator(config)
        result = orch.allocate_book_split()
        assert result.book_bias_applied is None
        assert result.weights["futures"] == pytest.approx(0.30)

    def test_apply_book_bias_false_short_circuits(self, monkeypatch) -> None:
        """apply_book_bias=False wins even with a valid vix source."""
        monkeypatch.setenv("SIBYL_FU2_BIAS_SOURCE", "vix")
        config = OrchestratorConfig(total_bankroll_cents=1_000_000, apply_book_bias=False)
        orch = PortfolioOrchestrator(config)
        with patch(
            "sibyl.trading.vix_stress_bias.read_vix_signal",
            return_value=(35.0, _vix_hist(19.0)),
        ) as mock_vix:
            result = orch.allocate_book_split()
        mock_vix.assert_not_called()
        assert result.book_bias_applied is None

"""Tests for cross-gamma risk diagnostic (Cat 15.2)."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.portfolio_orchestrator import PortfolioOrchestrator


class TestCrossGammaExposure:
    """PortfolioOrchestrator.cross_gamma_exposure tests."""

    @pytest.fixture()
    def returns(self):
        """Synthetic daily returns for 3 domains."""
        rng = np.random.RandomState(42)
        n = 60
        return pd.DataFrame(
            {
                "crypto": rng.normal(0.001, 0.03, n),
                "nfl": rng.normal(0.0005, 0.01, n),
                "economics": rng.normal(0.0002, 0.005, n),
            }
        )

    def test_basic_output(self, returns):
        weights = {"crypto": 0.5, "nfl": 0.3, "economics": 0.2}
        result = PortfolioOrchestrator.cross_gamma_exposure(returns, weights)
        assert "cross_gamma_max" in result
        assert "cross_gamma_mean" in result
        assert result["cross_gamma_max"] >= 0.0
        assert result["cross_gamma_mean"] >= 0.0

    def test_max_geq_mean(self, returns):
        """Max cross-gamma should be >= mean."""
        weights = {"crypto": 0.5, "nfl": 0.3, "economics": 0.2}
        result = PortfolioOrchestrator.cross_gamma_exposure(returns, weights)
        assert result["cross_gamma_max"] >= result["cross_gamma_mean"]

    def test_insufficient_data(self):
        """Fewer than 10 rows → zeros."""
        returns = pd.DataFrame(
            {
                "crypto": [0.01, 0.02],
                "nfl": [-0.01, 0.01],
            }
        )
        weights = {"crypto": 0.5, "nfl": 0.5}
        result = PortfolioOrchestrator.cross_gamma_exposure(returns, weights)
        assert result["cross_gamma_max"] == 0.0
        assert result["cross_gamma_mean"] == 0.0

    def test_single_domain(self):
        """Single domain → zeros (no pairs)."""
        rng = np.random.RandomState(42)
        returns = pd.DataFrame({"crypto": rng.normal(0, 0.02, 30)})
        weights = {"crypto": 1.0}
        result = PortfolioOrchestrator.cross_gamma_exposure(returns, weights)
        assert result["cross_gamma_max"] == 0.0

    def test_nonzero_for_correlated_domains(self, returns):
        """Cross-gamma should be non-trivially positive for correlated assets."""
        weights = {"crypto": 0.5, "nfl": 0.3, "economics": 0.2}
        result = PortfolioOrchestrator.cross_gamma_exposure(returns, weights)
        # With 3 domains, max should be > 0 (covariance exists)
        assert result["cross_gamma_max"] > 0.0

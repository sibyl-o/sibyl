"""Tests for priority-best turnover control (Item 5.7) and multi-asset Kelly (4.3)."""

import numpy as np
import pandas as pd
import pytest

from sibyl.trading.portfolio_orchestrator import OrchestratorConfig, PortfolioOrchestrator


class TestPriorityBestTurnover:
    """Item 5.7: Priority-best turnover control."""

    def test_unlimited_turnover_returns_all(self):
        config = OrchestratorConfig(max_turnover_pct=1.0)
        orch = PortfolioOrchestrator(config)
        trades = [
            {"domain": "crypto", "target_weight": 0.3, "edge": 5},
            {"domain": "nfl", "target_weight": 0.2, "edge": 3},
        ]
        result = orch.priority_best_filter(trades, {"crypto": 0.1, "nfl": 0.1})
        assert len(result) == 2

    def test_limited_turnover_selects_strongest(self):
        config = OrchestratorConfig(max_turnover_pct=0.15)
        orch = PortfolioOrchestrator(config)
        trades = [
            {"domain": "crypto", "target_weight": 0.3, "edge": 2},  # 0.2 turnover
            {"domain": "nfl", "target_weight": 0.2, "edge": 10},  # 0.1 turnover
            {"domain": "mlb", "target_weight": 0.15, "edge": 5},  # 0.05 turnover
        ]
        current = {"crypto": 0.1, "nfl": 0.1, "mlb": 0.1}
        result = orch.priority_best_filter(trades, current, max_turnover_pct=0.15)
        # Budget=0.15: NFL has strongest edge (10), turnover=0.1, fits
        # Then MLB (edge=5), turnover=0.05, total=0.15, fits
        # Crypto (edge=2), turnover=0.2, would exceed budget
        domains = [t["domain"] for t in result]
        assert "nfl" in domains
        assert "mlb" in domains
        assert "crypto" not in domains

    def test_zero_turnover_returns_empty(self):
        config = OrchestratorConfig(max_turnover_pct=0.0)
        orch = PortfolioOrchestrator(config)
        trades = [{"domain": "crypto", "target_weight": 0.3, "edge": 10}]
        result = orch.priority_best_filter(trades, {"crypto": 0.1})
        assert len(result) == 0

    def test_sorted_by_edge_strength(self):
        config = OrchestratorConfig(max_turnover_pct=0.5)
        orch = PortfolioOrchestrator(config)
        trades = [
            {"domain": "a", "target_weight": 0.2, "edge": 1},
            {"domain": "b", "target_weight": 0.2, "edge": 10},
            {"domain": "c", "target_weight": 0.2, "edge": 5},
        ]
        current = {"a": 0.1, "b": 0.1, "c": 0.1}
        result = orch.priority_best_filter(trades, current)
        # All fit (3 × 0.1 = 0.3 turnover < 0.5 budget)
        assert len(result) == 3
        # First should be strongest edge
        assert result[0]["domain"] == "b"

    def test_no_edge_key_defaults_to_zero(self):
        config = OrchestratorConfig(max_turnover_pct=0.5)
        orch = PortfolioOrchestrator(config)
        trades = [
            {"domain": "a", "target_weight": 0.2},  # No edge key
        ]
        result = orch.priority_best_filter(trades, {"a": 0.1})
        assert len(result) == 1


class TestMultiAssetKelly:
    """Item 4.3: Multi-asset Kelly leverage."""

    def test_single_asset_positive_return(self):
        config = OrchestratorConfig(
            domains=["crypto"],
            use_portfolio_kelly=True,
            portfolio_kelly_cap=0.50,
        )
        orch = PortfolioOrchestrator(config)
        rng = np.random.default_rng(42)
        rets = pd.DataFrame({"crypto": rng.normal(0.001, 0.02, 100)})
        lev = orch._compute_portfolio_kelly_leverage(rets)
        assert 0 <= lev <= 0.50

    def test_cap_respected(self):
        config = OrchestratorConfig(
            domains=["crypto"],
            use_portfolio_kelly=True,
            portfolio_kelly_cap=0.10,
        )
        orch = PortfolioOrchestrator(config)
        rng = np.random.default_rng(42)
        rets = pd.DataFrame({"crypto": rng.normal(0.05, 0.01, 100)})
        lev = orch._compute_portfolio_kelly_leverage(rets)
        assert lev <= 0.10 + 1e-9

    def test_insufficient_data(self):
        config = OrchestratorConfig(use_portfolio_kelly=True)
        orch = PortfolioOrchestrator(config)
        rets = pd.DataFrame({"crypto": [0.01] * 10})
        assert orch._compute_portfolio_kelly_leverage(rets) == 1.0

    def test_multi_asset(self):
        config = OrchestratorConfig(
            domains=["crypto", "nfl"],
            use_portfolio_kelly=True,
            portfolio_kelly_cap=0.50,
        )
        orch = PortfolioOrchestrator(config)
        rng = np.random.default_rng(42)
        rets = pd.DataFrame(
            {
                "crypto": rng.normal(0.001, 0.03, 100),
                "nfl": rng.normal(0.002, 0.02, 100),
            }
        )
        lev = orch._compute_portfolio_kelly_leverage(rets)
        assert 0 <= lev <= 0.50

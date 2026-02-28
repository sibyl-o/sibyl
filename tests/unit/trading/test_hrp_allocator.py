"""Tests for HRPAllocator — Hierarchical Risk Parity (Lopez de Prado)."""

from __future__ import annotations

import json

import numpy as np
import pytest

from sibyl.trading.portfolio_allocator import (
    AllocationResult,
    HRPAllocator,
    PortfolioConfig,
)

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def config():
    return PortfolioConfig(
        domains=["nfl", "crypto", "economics"],
        min_weight=0.05,
        max_weight=0.60,
    )


@pytest.fixture
def allocator(config):
    return HRPAllocator(config=config)


@pytest.fixture
def three_domain_returns():
    """Synthetic return histories for 3 domains (200 periods each)."""
    rng = np.random.RandomState(42)
    return {
        "nfl": list(rng.normal(0.02, 0.05, 200)),
        "crypto": list(rng.normal(0.03, 0.15, 200)),  # Higher vol
        "economics": list(rng.normal(0.01, 0.03, 200)),  # Lowest vol
    }


# ── Core Allocation ──────────────────────────────────────────────────


class TestAllocate:
    def test_allocate_returns_allocation_result(
        self, allocator, three_domain_returns
    ):
        """allocate() returns an AllocationResult instance."""
        result = allocator.allocate(three_domain_returns)
        assert isinstance(result, AllocationResult)

    def test_weights_sum_to_one(self, allocator, three_domain_returns):
        """HRP weights must sum to 1.0."""
        result = allocator.allocate(three_domain_returns)
        assert sum(result.weights.values()) == pytest.approx(1.0)

    def test_respects_max_weight(self, three_domain_returns):
        """No domain exceeds PortfolioConfig.max_weight."""
        cfg = PortfolioConfig(
            domains=["nfl", "crypto", "economics"],
            max_weight=0.50,
            min_weight=0.05,
        )
        a = HRPAllocator(config=cfg)
        result = a.allocate(three_domain_returns)
        for w in result.weights.values():
            assert w <= cfg.max_weight + 1e-9

    def test_respects_min_weight(self, three_domain_returns):
        """Every domain gets at least min_weight."""
        cfg = PortfolioConfig(
            domains=["nfl", "crypto", "economics"],
            min_weight=0.10,
            max_weight=0.60,
        )
        a = HRPAllocator(config=cfg)
        result = a.allocate(three_domain_returns)
        for w in result.weights.values():
            assert w >= cfg.min_weight - 1e-9


# ── Edge Cases ───────────────────────────────────────────────────────


class TestEdgeCases:
    def test_single_domain_gets_full_weight(self):
        """Single domain should get weight = 1.0."""
        cfg = PortfolioConfig(domains=["crypto"], min_weight=0.05, max_weight=0.60)
        a = HRPAllocator(config=cfg)
        result = a.allocate({"crypto": [0.01, 0.02, -0.01, 0.03, 0.0]})
        assert result.weights["crypto"] == pytest.approx(1.0)

    def test_allocate_insufficient_data(self, allocator):
        """With < 2 data points, fall back to equal weights."""
        returns = {
            "nfl": [0.01],
            "crypto": [0.02],
            "economics": [0.0],
        }
        result = allocator.allocate(returns)
        for w in result.weights.values():
            assert w == pytest.approx(1.0 / 3, abs=0.01)


# ── Inverse-Variance Property ───────────────────────────────────────


class TestInverseVariance:
    def test_low_vol_domain_gets_more_weight(self):
        """A domain with lower variance should get higher HRP weight.

        HRP allocates inversely proportional to cluster variance, so
        economics (vol=0.03) should get more weight than crypto (vol=0.15).
        """
        rng = np.random.RandomState(123)
        returns = {
            "crypto": list(rng.normal(0.0, 0.15, 500)),
            "economics": list(rng.normal(0.0, 0.03, 500)),
        }
        cfg = PortfolioConfig(
            domains=["crypto", "economics"],
            min_weight=0.01,
            max_weight=0.99,
        )
        a = HRPAllocator(config=cfg)
        result = a.allocate(returns)
        assert result.weights["economics"] > result.weights["crypto"]


# ── Persistence ──────────────────────────────────────────────────────


class TestPersistence:
    def test_save_load_roundtrip(self, allocator, three_domain_returns, tmp_path):
        """save/load preserves allocator state and weights."""
        result_before = allocator.allocate(three_domain_returns)

        path = tmp_path / "hrp.json"
        allocator.save(str(path))

        loaded = HRPAllocator.load(str(path))
        result_after = loaded.allocate(three_domain_returns)

        for domain in result_before.weights:
            assert result_before.weights[domain] == pytest.approx(
                result_after.weights[domain], abs=1e-6
            )

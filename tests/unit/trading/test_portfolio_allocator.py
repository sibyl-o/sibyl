"""Tests for BlackLittermanAllocator — cross-domain capital allocation."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.trading.portfolio_allocator import (
    AllocationResult,
    BlackLittermanAllocator,
    PortfolioConfig,
)

# ── Fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def config():
    return PortfolioConfig(
        domains=["nfl", "crypto", "economics"],
        risk_aversion=2.5,
        tau=0.05,
        min_weight=0.05,
        max_weight=0.60,
    )


@pytest.fixture
def allocator(config):
    return BlackLittermanAllocator(config=config)


# ── Constructor ───────────────────────────────────────────────────────


class TestInit:
    def test_defaults(self):
        a = BlackLittermanAllocator()
        assert len(a.domains) == 6  # All 6 domains

    def test_custom_config(self, config):
        a = BlackLittermanAllocator(config=config)
        assert a.domains == ["nfl", "crypto", "economics"]

    def test_initial_equal_weights(self, allocator):
        for domain in ["nfl", "crypto", "economics"]:
            w = allocator.get_domain_weight(domain)
            assert w == pytest.approx(1 / 3, abs=0.01)

    def test_unknown_domain_weight(self, allocator):
        """Unknown domain returns 0.0 (no allocation) — Trading C4 fix."""
        assert allocator.get_domain_weight("politics") == 0.0


# ── Update Views ──────────────────────────────────────────────────────


class TestUpdateViews:
    def test_add_view(self, allocator):
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        assert "crypto" in allocator._views

    def test_unknown_domain_ignored(self, allocator):
        allocator.update_views("politics", expected_edge=0.1, confidence=0.5)
        assert "politics" not in allocator._views

    def test_confidence_clamped(self, allocator):
        allocator.update_views("crypto", expected_edge=0.08, confidence=1.5)
        _, conf = allocator._views["crypto"]
        assert conf <= 1.0

    def test_overwrite_view(self, allocator):
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        allocator.update_views("crypto", expected_edge=0.10, confidence=0.9)
        edge, conf = allocator._views["crypto"]
        assert edge == 0.10
        assert conf == 0.9


# ── Allocate ──────────────────────────────────────────────────────────


class TestAllocate:
    def test_allocate_no_views(self, allocator):
        """Without views, should return near-equal weights."""
        result = allocator.allocate()
        assert isinstance(result, AllocationResult)
        assert result.n_views == 0
        total = sum(result.weights.values())
        assert total == pytest.approx(1.0)

    def test_allocate_with_views(self, allocator):
        allocator.update_views("crypto", expected_edge=0.10, confidence=0.8)
        allocator.update_views("nfl", expected_edge=0.03, confidence=0.5)
        result = allocator.allocate()
        assert result.n_views == 2
        assert sum(result.weights.values()) == pytest.approx(1.0)
        # Crypto should get higher weight (higher edge + confidence)
        assert result.weights["crypto"] >= result.weights["nfl"]

    def test_allocate_strong_view_increases_weight(self, allocator):
        result_before = allocator.allocate()
        w_before = result_before.weights["crypto"]

        allocator.update_views("crypto", expected_edge=0.15, confidence=0.95)
        result_after = allocator.allocate()
        w_after = result_after.weights["crypto"]

        assert w_after > w_before

    def test_weights_sum_to_one(self, allocator):
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        allocator.update_views("nfl", expected_edge=0.05, confidence=0.6)
        allocator.update_views("economics", expected_edge=0.02, confidence=0.4)
        result = allocator.allocate()
        assert sum(result.weights.values()) == pytest.approx(1.0)

    def test_weights_constrained(self, allocator):
        allocator.update_views("crypto", expected_edge=0.50, confidence=0.99)
        result = allocator.allocate()
        for w in result.weights.values():
            assert w >= allocator._config.min_weight - 0.001
            assert w <= allocator._config.max_weight + 0.001

    def test_result_fields(self, allocator):
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        result = allocator.allocate()
        assert "crypto" in result.posterior_returns
        assert "crypto" in result.equilibrium_returns
        assert result.n_views == 1


# ── Get Domain Weight ─────────────────────────────────────────────────


class TestGetDomainWeight:
    def test_after_allocate(self, allocator):
        allocator.update_views("crypto", expected_edge=0.10, confidence=0.8)
        allocator.allocate()
        w = allocator.get_domain_weight("crypto")
        assert 0.05 <= w <= 0.60

    def test_unknown_domain_returns_zero(self, allocator):
        """Trading C4: unknown domains get 0.0 weight (was 1.0)."""
        assert allocator.get_domain_weight("unknown") == 0.0


# ── Update From Tracker ──────────────────────────────────────────────


class TestUpdateFromTracker:
    def test_with_tracker(self, config):
        tracker = MagicMock()
        # Return some P&L data for each domain
        tracker.get_domain_pnl.side_effect = lambda d: list(np.random.randn(50))
        a = BlackLittermanAllocator(config=config, tracker=tracker)
        a.update_from_tracker()
        # Should not be identity anymore
        assert not np.allclose(a._cov, np.eye(3) * 0.01)

    def test_without_tracker(self, allocator):
        # Should not raise
        allocator.update_from_tracker()

    def test_tracker_returns_none(self, config):
        tracker = MagicMock()
        tracker.get_domain_pnl.return_value = None
        a = BlackLittermanAllocator(config=config, tracker=tracker)
        a.update_from_tracker()  # Should not crash

    def test_tracker_equilibrium(self, config):
        config.equilibrium_method = "tracker"
        tracker = MagicMock()
        tracker.get_domain_accuracy.side_effect = lambda d: {
            "nfl": 0.65,
            "crypto": 0.80,
            "economics": 0.55,
        }.get(d, 0.5)
        a = BlackLittermanAllocator(config=config, tracker=tracker)
        result = a.allocate()
        # Weights should still sum to 1
        assert sum(result.weights.values()) == pytest.approx(1.0)


# ── PortfolioConfig ──────────────────────────────────────────────────


class TestPortfolioConfig:
    def test_defaults(self):
        c = PortfolioConfig()
        assert len(c.domains) == 6
        assert c.risk_aversion == 2.5
        assert c.min_weight == 0.05
        assert c.max_weight == 0.60

    def test_custom(self):
        c = PortfolioConfig(
            domains=["crypto", "nfl"],
            risk_aversion=3.0,
            tau=0.1,
        )
        assert len(c.domains) == 2
        assert c.risk_aversion == 3.0


# ── AllocationResult ──────────────────────────────────────────────────


class TestAllocationResult:
    def test_frozen(self):
        r = AllocationResult(
            weights={"crypto": 0.5, "nfl": 0.5},
            posterior_returns={"crypto": 0.08, "nfl": 0.05},
            equilibrium_returns={"crypto": 0.04, "nfl": 0.04},
            n_views=2,
        )
        with pytest.raises(AttributeError):
            r.weights = {}  # type: ignore[misc]


# ── Persistence ───────────────────────────────────────────────────────


class TestPersistence:
    def test_save_load_roundtrip(self, allocator, tmp_path):
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        allocator.allocate()

        path = tmp_path / "allocator.json"
        allocator.save(path)

        loaded = BlackLittermanAllocator.load(path)
        w1 = allocator.get_domain_weight("crypto")
        w2 = loaded.get_domain_weight("crypto")
        assert w1 == pytest.approx(w2, abs=0.01)

    def test_save_file_format(self, allocator, tmp_path):
        path = tmp_path / "allocator.json"
        allocator.save(path)
        data = json.loads(path.read_text())
        assert "domains" in data
        assert "weights" in data
        assert "config" in data

    def test_load_preserves_views(self, allocator, tmp_path):
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        path = tmp_path / "allocator.json"
        allocator.save(path)

        loaded = BlackLittermanAllocator.load(path)
        assert "crypto" in loaded._views
        edge, conf = loaded._views["crypto"]
        assert edge == pytest.approx(0.08)
        assert conf == pytest.approx(0.7)


# ── Edge Cases ────────────────────────────────────────────────────────


class TestEdgeCases:
    def test_single_domain(self):
        config = PortfolioConfig(domains=["crypto"])
        a = BlackLittermanAllocator(config=config)
        a.update_views("crypto", expected_edge=0.10, confidence=0.8)
        result = a.allocate()
        assert result.weights["crypto"] == pytest.approx(1.0)

    def test_all_zero_views(self, allocator):
        for d in allocator.domains:
            allocator.update_views(d, expected_edge=0.0, confidence=0.5)
        result = allocator.allocate()
        assert sum(result.weights.values()) == pytest.approx(1.0)

    def test_very_high_risk_aversion(self):
        config = PortfolioConfig(
            domains=["crypto", "nfl"],
            risk_aversion=100.0,
        )
        a = BlackLittermanAllocator(config=config)
        a.update_views("crypto", expected_edge=0.10, confidence=0.8)
        result = a.allocate()
        assert sum(result.weights.values()) == pytest.approx(1.0)

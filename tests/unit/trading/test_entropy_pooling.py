"""Tests for EntropyPoolingAllocator."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.trading.portfolio_allocator import (
    AllocationResult,
    EntropyPoolingAllocator,
    EntropyView,
)


class TestEntropyView:
    def test_create(self) -> None:
        v = EntropyView(domain="crypto", expected_return=0.05, confidence=0.8)
        assert v.domain == "crypto"
        assert v.view_type == "equality"

    def test_inequality(self) -> None:
        v = EntropyView(
            domain="nfl",
            expected_return=0.03,
            confidence=0.6,
            view_type="inequality_gt",
        )
        assert v.view_type == "inequality_gt"


class TestEntropyPoolingAllocator:
    @pytest.fixture
    def returns(self) -> dict[str, list[float]]:
        rng = np.random.RandomState(42)
        return {
            "crypto": rng.normal(0.02, 0.10, 100).tolist(),
            "nfl": rng.normal(0.01, 0.05, 100).tolist(),
            "weather": rng.normal(0.005, 0.03, 100).tolist(),
        }

    def test_allocate_no_views(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        result = alloc.allocate(returns, views=[])
        assert isinstance(result, AllocationResult)
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6
        # No views → equal weights (prior)
        for w in result.weights.values():
            assert abs(w - 1 / 3) < 0.01

    def test_allocate_with_view(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [EntropyView(domain="crypto", expected_return=0.08, confidence=0.9)]
        result = alloc.allocate(returns, views=views)
        # Crypto should get more weight with bullish view
        assert result.weights["crypto"] > result.weights["nfl"]

    def test_weights_sum_to_one(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [
            EntropyView(domain="crypto", expected_return=0.05, confidence=0.7),
            EntropyView(domain="nfl", expected_return=0.03, confidence=0.6),
        ]
        result = alloc.allocate(returns, views=views)
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

    def test_respects_max_weight(self, returns) -> None:
        alloc = EntropyPoolingAllocator(max_weight=0.5)
        views = [EntropyView(domain="crypto", expected_return=0.20, confidence=1.0)]
        result = alloc.allocate(returns, views=views)
        assert result.weights["crypto"] <= 0.5 + 1e-4

    def test_respects_min_weight(self, returns) -> None:
        alloc = EntropyPoolingAllocator(min_weight=0.1)
        views = [EntropyView(domain="crypto", expected_return=0.20, confidence=1.0)]
        result = alloc.allocate(returns, views=views)
        for w in result.weights.values():
            assert w >= 0.1 - 1e-6

    def test_single_domain(self) -> None:
        alloc = EntropyPoolingAllocator()
        returns = {"crypto": [0.01, 0.02, -0.01, 0.03]}
        result = alloc.allocate(returns, views=[])
        assert result.weights["crypto"] == 1.0

    def test_save_load_roundtrip(self, tmp_path) -> None:
        alloc = EntropyPoolingAllocator(min_weight=0.1, max_weight=0.7)
        path = str(tmp_path / "ep.json")
        alloc.save(path)
        loaded = EntropyPoolingAllocator.load(path)
        assert loaded._min_weight == 0.1
        assert loaded._max_weight == 0.7

    def test_n_views_in_result(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [
            EntropyView(domain="crypto", expected_return=0.05, confidence=0.7),
            EntropyView(domain="nfl", expected_return=0.03, confidence=0.6),
        ]
        result = alloc.allocate(returns, views=views)
        assert result.n_views == 2

    def test_empty_returns(self) -> None:
        alloc = EntropyPoolingAllocator()
        result = alloc.allocate({}, views=[])
        assert result.weights == {}
        assert result.n_views == 0

    def test_view_for_unknown_domain_ignored(self, returns) -> None:
        alloc = EntropyPoolingAllocator()
        views = [EntropyView(domain="politics", expected_return=0.05, confidence=0.9)]
        result = alloc.allocate(returns, views=views)
        # Unknown domain view is ignored, falls back to equal weights
        assert abs(sum(result.weights.values()) - 1.0) < 1e-6

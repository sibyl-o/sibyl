"""Cointegration gate for StatArbStrategy (urca via R, manual Engle-Granger fallback).

The R path is gmk-only (urca); here we force the Python fallback (get_rbridge → None)
so the gate logic is exercised deterministically without R. The point: only trade a
spread that's actually stationary, and only when the gate is enabled (advisory off
by default).
"""

from __future__ import annotations

from collections import deque

import numpy as np

from sibyl.trading.stat_arb import (
    StatArbConfig,
    StatArbStrategy,
    _engle_granger_cointegrated,
)


def _cointegrated_pair(n: int = 150, seed: int = 1) -> tuple[list[float], list[float]]:
    rng = np.random.default_rng(seed)
    b = np.cumsum(rng.standard_normal(n)) + 100.0  # random walk
    a = 2.0 * b + rng.standard_normal(n) * 0.5  # a = 2b + stationary noise → cointegrated
    return a.tolist(), b.tolist()


def _random_walk_pair(n: int = 150, seed: int = 0) -> tuple[list[float], list[float]]:
    # seed 0 is a representative non-cointegrated draw (the test's residual ADF has
    # a verified ~4% false-positive rate on independent RWs, as a 5% test should).
    rng = np.random.default_rng(seed)
    a = np.cumsum(rng.standard_normal(n)) + 100.0
    b = np.cumsum(rng.standard_normal(n)) + 100.0  # independent → not cointegrated
    return a.tolist(), b.tolist()


class TestEngleGranger:
    def test_cointegrated_pair_detected(self) -> None:
        a, b = _cointegrated_pair()
        assert _engle_granger_cointegrated(a, b) is True

    def test_independent_random_walks_not_cointegrated(self) -> None:
        a, b = _random_walk_pair()
        assert _engle_granger_cointegrated(a, b) is False

    def test_too_short_returns_none(self) -> None:
        assert _engle_granger_cointegrated([1.0, 2.0, 3.0], [1.0, 2.0, 3.0]) is None

    def test_length_mismatch_returns_none(self) -> None:
        assert _engle_granger_cointegrated([1.0] * 30, [1.0] * 25) is None


def _seed_pair(strategy: StatArbStrategy, key: str, legs: tuple[list[float], list[float]]):
    """Register a pair and populate its leg + spread history directly."""
    strategy.add_pair("A", "B")
    pair = strategy._pairs[key]
    a, b = legs
    pair.price_a_history = deque(a, maxlen=200)
    pair.price_b_history = deque(b, maxlen=200)
    # A low-variance spread history (std ~0.5) + a divergent current spread → huge
    # z-score, so a signal WOULD fire if the cointegration gate doesn't block it.
    rng = np.random.default_rng(7)
    pair.spread_history = deque((rng.standard_normal(30) * 0.5).tolist(), maxlen=200)
    pair.price_a = 60
    pair.price_b = 40  # current_spread = 20 → z ~ 40 >> threshold
    return pair


class TestCointegrationGate:
    def test_gate_off_by_default_does_not_block(self, monkeypatch) -> None:
        # require_cointegration defaults False → baseline behaviour, no gate.
        monkeypatch.setattr("sibyl.ipc.r_bridge.get_rbridge", lambda: None)
        s = StatArbStrategy(StatArbConfig(min_observations=20))
        pair = _seed_pair(s, "A|B", _random_walk_pair())  # not cointegrated
        signals = s._check_pair(pair)
        assert signals  # divergent z still trades — cointegration not consulted
        assert pair.cointegrated is None  # gate never ran

    def test_gate_blocks_non_cointegrated_pair(self, monkeypatch) -> None:
        monkeypatch.setattr("sibyl.ipc.r_bridge.get_rbridge", lambda: None)
        s = StatArbStrategy(StatArbConfig(min_observations=20, require_cointegration=True))
        pair = _seed_pair(s, "A|B", _random_walk_pair())
        signals = s._check_pair(pair)
        assert signals == []  # blocked: spread isn't stationary
        assert pair.cointegrated is False

    def test_gate_allows_cointegrated_pair(self, monkeypatch) -> None:
        monkeypatch.setattr("sibyl.ipc.r_bridge.get_rbridge", lambda: None)
        s = StatArbStrategy(StatArbConfig(min_observations=20, require_cointegration=True))
        pair = _seed_pair(s, "A|B", _cointegrated_pair())
        signals = s._check_pair(pair)
        assert pair.cointegrated is True
        assert signals  # cointegrated + divergent → trades as normal

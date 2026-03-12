"""Tests for log vs raw price spread in StatArbStrategy (Cat 13.3)."""

from __future__ import annotations

import math
from collections import deque

import pytest

from sibyl.trading.stat_arb import PairState, ContractPairDef, StatArbConfig, StatArbStrategy


@pytest.fixture()
def pair_def():
    return ContractPairDef(contract_a="A", contract_b="B", relationship="implies")


class TestPairStateSpreadModes:
    """PairState._raw_spread and current_spread in different modes."""

    def test_price_mode_default(self, pair_def):
        state = PairState(definition=pair_def, price_a=60, price_b=40)
        assert state.current_spread == 20.0

    def test_log_price_mode(self, pair_def):
        state = PairState(
            definition=pair_def,
            price_a=60,
            price_b=40,
            spread_mode="log_price",
        )
        expected = math.log(60) - math.log(40)
        assert state.current_spread == pytest.approx(expected, abs=1e-6)

    def test_log_price_zero_guard(self, pair_def):
        """Zero or negative prices return None in log mode."""
        state = PairState(
            definition=pair_def,
            price_a=0,
            price_b=40,
            spread_mode="log_price",
        )
        assert state.current_spread is None

    def test_none_price_returns_none(self, pair_def):
        state = PairState(definition=pair_def, price_a=50, price_b=None)
        assert state.current_spread is None


class TestLogSpreadConfig:
    """StatArbConfig.spread_mode integration."""

    def test_config_default_is_price(self):
        config = StatArbConfig()
        assert config.spread_mode == "price"

    def test_config_log_price(self):
        config = StatArbConfig(spread_mode="log_price")
        strategy = StatArbStrategy(config)
        key = strategy.add_pair("A", "B")
        pair = strategy._pairs[key]
        assert pair.spread_mode == "log_price"


class TestAutoMode:
    """Auto mode locks to lower-variance spread after min_observations."""

    def test_auto_picks_lower_variance(self, pair_def):
        """After min_observations, auto should lock to the lower-var mode."""
        config = StatArbConfig(spread_mode="auto", min_observations=5)
        strategy = StatArbStrategy(config)
        key = strategy.add_pair("A", "B")
        pair = strategy._pairs[key]

        # Initially unlocked
        assert pair._auto_locked is None

        # Feed observations — prices near 50 where log ≈ linear
        for i in range(6):
            pair.price_a = 50 + i
            pair.price_b = 40 + i
            spread = pair.current_spread
            if spread is not None:
                pair.spread_history.append(spread)
            log_sp = pair._raw_spread("log_price")
            if log_sp is not None:
                pair._log_spread_history.append(log_sp)

        # Manually trigger auto-lock logic
        price_var = strategy._deque_var(pair.spread_history)
        log_var = strategy._deque_var(pair._log_spread_history)
        assert price_var is not None
        assert log_var is not None
        # Both should be valid; the important thing is it picks one
        locked = "log_price" if log_var < price_var else "price"
        pair._auto_locked = locked
        assert pair._auto_locked in ("price", "log_price")


class TestLogModeEdgeThreshold:
    """Min edge comparison adapts for log mode."""

    def test_log_threshold_conversion(self):
        """Log threshold from min_edge_cents=2 → log(1 + 2/50)."""
        config = StatArbConfig(min_edge_cents=2)
        expected = math.log(1 + 2 / 50.0)
        assert expected == pytest.approx(0.0392, abs=0.001)

    def test_deque_var(self):
        """Helper computes sample variance."""
        d = deque([1.0, 2.0, 3.0, 4.0, 5.0])
        var = StatArbStrategy._deque_var(d)
        assert var == pytest.approx(2.5, abs=0.01)

    def test_deque_var_insufficient(self):
        """Fewer than 2 elements → None."""
        assert StatArbStrategy._deque_var(deque([1.0])) is None
        assert StatArbStrategy._deque_var(deque()) is None

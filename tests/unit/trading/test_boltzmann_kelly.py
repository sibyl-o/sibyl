"""Tests for Boltzmann wealth-adjusted Kelly criterion."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.trading.boltzmann_kelly import (
    BoltzmannKellyCalculator,
    BoltzmannKellyConfig,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def calculator() -> BoltzmannKellyCalculator:
    return BoltzmannKellyCalculator()


@pytest.fixture
def conservative_calculator() -> BoltzmannKellyCalculator:
    config = BoltzmannKellyConfig(temperature=3.0, base_kelly_cap=0.15)
    return BoltzmannKellyCalculator(config=config)


@pytest.fixture
def normal_pnl() -> np.ndarray:
    rng = np.random.default_rng(42)
    return rng.normal(loc=0.01, scale=0.05, size=200)


@pytest.fixture
def heavy_tail_pnl() -> np.ndarray:
    rng = np.random.default_rng(42)
    # Student-t with df=2 (very heavy tails)
    return rng.standard_t(df=2, size=200) * 0.05


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestBoltzmannKellyConfig:
    def test_defaults(self) -> None:
        cfg = BoltzmannKellyConfig()
        assert cfg.base_kelly_cap == 0.25
        assert cfg.temperature == 1.0
        assert cfg.wealth_lookback == 100
        assert cfg.min_trades == 20
        assert cfg.tail_adjustment is True

    def test_custom(self) -> None:
        cfg = BoltzmannKellyConfig(
            base_kelly_cap=0.10,
            temperature=2.5,
            wealth_lookback=50,
            min_trades=10,
            tail_adjustment=False,
        )
        assert cfg.base_kelly_cap == 0.10
        assert cfg.temperature == 2.5
        assert cfg.wealth_lookback == 50
        assert cfg.min_trades == 10
        assert cfg.tail_adjustment is False

    def test_frozen(self) -> None:
        cfg = BoltzmannKellyConfig()
        with pytest.raises(AttributeError):
            cfg.temperature = 5.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# kelly_fraction tests
# ---------------------------------------------------------------------------


class TestKellyFraction:
    def test_basic(self, calculator: BoltzmannKellyCalculator) -> None:
        # edge=0.10, cost=0.50 → kelly = 0.10 / (1 - 0.50) = 0.20
        assert calculator.kelly_fraction(0.10, 0.50) == pytest.approx(0.20)

    def test_capped_at_base(self, calculator: BoltzmannKellyCalculator) -> None:
        # edge=0.30, cost=0.40 → raw = 0.30 / 0.60 = 0.50 → capped at 0.25
        result = calculator.kelly_fraction(0.30, 0.40)
        assert result == pytest.approx(0.25)

    def test_zero_edge(self, calculator: BoltzmannKellyCalculator) -> None:
        assert calculator.kelly_fraction(0.0, 0.50) == 0.0

    def test_negative_edge(self, calculator: BoltzmannKellyCalculator) -> None:
        assert calculator.kelly_fraction(-0.05, 0.50) == 0.0

    def test_zero_cost(self, calculator: BoltzmannKellyCalculator) -> None:
        assert calculator.kelly_fraction(0.10, 0.0) == 0.0

    def test_cost_at_one(self, calculator: BoltzmannKellyCalculator) -> None:
        # cost=1.0 means contract is at 100c, no room for profit
        assert calculator.kelly_fraction(0.10, 1.0) == 0.0

    def test_custom_cap(self, conservative_calculator: BoltzmannKellyCalculator) -> None:
        # With base_kelly_cap=0.15, edge=0.30, cost=0.40 → raw=0.50 → capped at 0.15
        result = conservative_calculator.kelly_fraction(0.30, 0.40)
        assert result == pytest.approx(0.15)


# ---------------------------------------------------------------------------
# boltzmann_adjustment tests
# ---------------------------------------------------------------------------


class TestBoltzmannAdjustment:
    def test_always_reduces(self, calculator: BoltzmannKellyCalculator) -> None:
        # exp(-1.0 / tail_index) < 1 for any positive temperature
        for tail in [1.0, 2.0, 5.0, 10.0]:
            adj = calculator.boltzmann_adjustment(0.20, 1.0, tail)
            assert adj <= 0.20
            assert adj > 0.0

    def test_higher_temperature_more_conservative(
        self,
        calculator: BoltzmannKellyCalculator,
    ) -> None:
        adj_low = calculator.boltzmann_adjustment(0.20, 0.5, 3.0)
        adj_high = calculator.boltzmann_adjustment(0.20, 3.0, 3.0)
        assert adj_high < adj_low

    def test_heavier_tails_more_conservative(
        self,
        calculator: BoltzmannKellyCalculator,
    ) -> None:
        # Lower tail_index = heavier tails → smaller adjustment
        adj_heavy = calculator.boltzmann_adjustment(0.20, 1.0, 1.5)
        adj_light = calculator.boltzmann_adjustment(0.20, 1.0, 5.0)
        assert adj_heavy < adj_light

    def test_zero_kelly(self, calculator: BoltzmannKellyCalculator) -> None:
        assert calculator.boltzmann_adjustment(0.0, 1.0, 3.0) == 0.0

    def test_zero_tail_index(self, calculator: BoltzmannKellyCalculator) -> None:
        # Degenerate tail → 0
        assert calculator.boltzmann_adjustment(0.20, 1.0, 0.0) == 0.0

    def test_negative_tail_index(self, calculator: BoltzmannKellyCalculator) -> None:
        assert calculator.boltzmann_adjustment(0.20, 1.0, -1.0) == 0.0


# ---------------------------------------------------------------------------
# estimate_tail_index tests
# ---------------------------------------------------------------------------


class TestEstimateTailIndex:
    def test_normal_returns_higher_tail(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
    ) -> None:
        tail = calculator.estimate_tail_index(normal_pnl)
        # Normal distribution has no power-law tail; Hill estimator will
        # yield a relatively high alpha
        assert tail > 2.0

    def test_heavy_tail_returns_lower_index(
        self,
        calculator: BoltzmannKellyCalculator,
        heavy_tail_pnl: np.ndarray,
    ) -> None:
        tail = calculator.estimate_tail_index(heavy_tail_pnl)
        # t(2) has theoretical tail index ~2
        assert tail < 10.0

    def test_heavy_vs_normal(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
        heavy_tail_pnl: np.ndarray,
    ) -> None:
        tail_normal = calculator.estimate_tail_index(normal_pnl)
        tail_heavy = calculator.estimate_tail_index(heavy_tail_pnl)
        assert tail_heavy < tail_normal

    def test_constant_returns_inf(self, calculator: BoltzmannKellyCalculator) -> None:
        constant = np.ones(50) * 0.01
        tail = calculator.estimate_tail_index(constant)
        assert tail == float("inf")

    def test_single_observation(self, calculator: BoltzmannKellyCalculator) -> None:
        tail = calculator.estimate_tail_index(np.array([0.05]))
        assert tail == float("inf")

    def test_empty_array(self, calculator: BoltzmannKellyCalculator) -> None:
        tail = calculator.estimate_tail_index(np.array([]))
        assert tail == float("inf")

    def test_all_zeros(self, calculator: BoltzmannKellyCalculator) -> None:
        tail = calculator.estimate_tail_index(np.zeros(50))
        assert tail == float("inf")


# ---------------------------------------------------------------------------
# wealth_entropy tests
# ---------------------------------------------------------------------------


class TestWealthEntropy:
    def test_positive(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
    ) -> None:
        ent = calculator.wealth_entropy(normal_pnl)
        assert ent > 0.0

    def test_empty(self, calculator: BoltzmannKellyCalculator) -> None:
        assert calculator.wealth_entropy(np.array([])) == 0.0

    def test_single(self, calculator: BoltzmannKellyCalculator) -> None:
        ent = calculator.wealth_entropy(np.array([0.05]))
        # Single element: p = [1.0], entropy = -1 * log(1) = 0
        assert ent == pytest.approx(0.0)

    def test_uniform_higher_entropy(
        self,
        calculator: BoltzmannKellyCalculator,
    ) -> None:
        # More dispersed wealth → higher entropy
        # Constant gains produce linearly growing wealth (1.01, 1.02, ...)
        uniform = np.ones(100) * 0.01
        # Exponentially growing gains produce exponential wealth trajectory
        # where late values dominate — concentrating the distribution
        concentrated = np.array([0.5**i for i in range(100, 0, -1)])
        concentrated = concentrated / concentrated.sum() * 100  # scale similarly

        ent_uniform = calculator.wealth_entropy(uniform)
        ent_concentrated = calculator.wealth_entropy(concentrated)
        assert ent_uniform > ent_concentrated


# ---------------------------------------------------------------------------
# compute (integration) tests
# ---------------------------------------------------------------------------


class TestCompute:
    def test_not_enough_trades(self, calculator: BoltzmannKellyCalculator) -> None:
        short_history = np.array([0.01, 0.02, -0.01])
        result = calculator.compute(0.10, 0.50, short_history)
        assert result.kelly_fraction == result.adjusted_fraction
        assert result.tail_index == 0.0
        assert result.wealth_entropy == 0.0

    def test_enough_trades_adjusts(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
    ) -> None:
        # edge=0.10, cost=0.50 → kelly = 0.10 / 0.50 = 0.20
        result = calculator.compute(0.10, 0.50, normal_pnl)
        assert result.kelly_fraction == pytest.approx(0.20)
        assert result.adjusted_fraction <= result.kelly_fraction
        assert result.adjusted_fraction > 0.0
        assert result.tail_index > 0.0
        assert result.wealth_entropy > 0.0

    def test_tail_adjustment_disabled(self) -> None:
        config = BoltzmannKellyConfig(tail_adjustment=False)
        calc = BoltzmannKellyCalculator(config=config)
        pnl = np.random.default_rng(42).normal(0.01, 0.05, size=200)
        result = calc.compute(0.10, 0.50, pnl)
        assert result.kelly_fraction == result.adjusted_fraction

    def test_zero_edge_compute(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
    ) -> None:
        result = calculator.compute(0.0, 0.50, normal_pnl)
        assert result.kelly_fraction == 0.0
        assert result.adjusted_fraction == 0.0

    def test_negative_edge_compute(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
    ) -> None:
        result = calculator.compute(-0.05, 0.50, normal_pnl)
        assert result.kelly_fraction == 0.0
        assert result.adjusted_fraction == 0.0

    def test_all_losses(self, calculator: BoltzmannKellyCalculator) -> None:
        losses = np.full(50, -0.05)
        # edge=0.10, cost=0.50 → kelly = 0.20
        result = calculator.compute(0.10, 0.50, losses)
        assert result.kelly_fraction == pytest.approx(0.20)
        # Should still produce valid adjusted fraction
        assert result.adjusted_fraction >= 0.0
        assert result.adjusted_fraction <= result.kelly_fraction

    def test_lookback_respected(self) -> None:
        config = BoltzmannKellyConfig(wealth_lookback=30)
        calc = BoltzmannKellyCalculator(config=config)
        rng = np.random.default_rng(99)
        pnl = rng.normal(0.01, 0.05, size=200)
        result = calc.compute(0.10, 0.50, pnl)
        # Should produce valid output using last 30 observations
        assert result.adjusted_fraction > 0.0
        assert result.adjusted_fraction <= result.kelly_fraction

    def test_result_has_correct_temperature(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
    ) -> None:
        result = calculator.compute(0.10, 0.50, normal_pnl)
        assert result.temperature == 1.0

    def test_heavy_tails_more_conservative_sizing(
        self,
        calculator: BoltzmannKellyCalculator,
        normal_pnl: np.ndarray,
        heavy_tail_pnl: np.ndarray,
    ) -> None:
        result_normal = calculator.compute(0.10, 0.50, normal_pnl)
        result_heavy = calculator.compute(0.10, 0.50, heavy_tail_pnl)
        assert result_heavy.adjusted_fraction < result_normal.adjusted_fraction

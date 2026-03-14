"""Tests for EV selectivity analysis."""

from __future__ import annotations

import pytest

from sibyl.trading.ev_selectivity import (
    BettingOpportunity,
    EVSelectivityAnalyzer,
    EVSelectivityConfig,
    EVSelectivityResult,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def analyzer() -> EVSelectivityAnalyzer:
    return EVSelectivityAnalyzer()


@pytest.fixture
def no_decay_analyzer() -> EVSelectivityAnalyzer:
    config = EVSelectivityConfig(edge_decay_rate=0.0)
    return EVSelectivityAnalyzer(config=config)


@pytest.fixture
def positive_edge_opportunities() -> list[BettingOpportunity]:
    """Five opportunities with varying positive edges."""
    return [
        BettingOpportunity(probability=0.60, odds=2.0, edge=0.20),
        BettingOpportunity(probability=0.55, odds=2.0, edge=0.10),
        BettingOpportunity(probability=0.52, odds=2.0, edge=0.04),
        BettingOpportunity(probability=0.70, odds=1.8, edge=0.26),
        BettingOpportunity(probability=0.58, odds=2.0, edge=0.16),
    ]


@pytest.fixture
def mixed_edge_opportunities() -> list[BettingOpportunity]:
    """Mix of positive and negative edges."""
    return [
        BettingOpportunity(probability=0.60, odds=2.0, edge=0.20),
        BettingOpportunity(probability=0.40, odds=2.0, edge=-0.20),
        BettingOpportunity(probability=0.55, odds=2.0, edge=0.10),
        BettingOpportunity(probability=0.30, odds=2.0, edge=-0.40),
        BettingOpportunity(probability=0.52, odds=2.0, edge=0.04),
    ]


# ---------------------------------------------------------------------------
# Config tests
# ---------------------------------------------------------------------------


class TestConfig:
    def test_defaults(self) -> None:
        cfg = EVSelectivityConfig()
        assert cfg.min_ev_threshold == 0.02
        assert cfg.bankroll == 10000.0
        assert cfg.edge_decay_rate == 0.01
        assert cfg.kelly_fraction == 0.25
        assert cfg.n_threshold_steps == 50

    def test_custom(self) -> None:
        cfg = EVSelectivityConfig(
            min_ev_threshold=0.05,
            bankroll=50000.0,
            edge_decay_rate=0.005,
            kelly_fraction=0.5,
            n_threshold_steps=100,
        )
        assert cfg.min_ev_threshold == 0.05
        assert cfg.bankroll == 50000.0
        assert cfg.edge_decay_rate == 0.005
        assert cfg.kelly_fraction == 0.5
        assert cfg.n_threshold_steps == 100

    def test_frozen(self) -> None:
        cfg = EVSelectivityConfig()
        with pytest.raises(AttributeError):
            cfg.bankroll = 999.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# BettingOpportunity tests
# ---------------------------------------------------------------------------


class TestBettingOpportunity:
    def test_creation(self) -> None:
        opp = BettingOpportunity(probability=0.6, odds=2.0, edge=0.2)
        assert opp.probability == 0.6
        assert opp.odds == 2.0
        assert opp.edge == 0.2
        assert opp.stake == 100.0

    def test_custom_stake(self) -> None:
        opp = BettingOpportunity(probability=0.6, odds=2.0, edge=0.2, stake=500.0)
        assert opp.stake == 500.0

    def test_frozen(self) -> None:
        opp = BettingOpportunity(probability=0.6, odds=2.0, edge=0.2)
        with pytest.raises(AttributeError):
            opp.edge = 0.5  # type: ignore[misc]


# ---------------------------------------------------------------------------
# EVSelectivityResult tests
# ---------------------------------------------------------------------------


class TestEVSelectivityResult:
    def test_defaults(self) -> None:
        result = EVSelectivityResult()
        assert result.optimal_threshold == 0.0
        assert result.expected_profit == 0.0
        assert result.n_qualifying == 0
        assert result.n_total == 0
        assert result.selectivity_score == 0.0
        assert result.ev_curve == []
        assert result.profit_per_bet == 0.0

    def test_mutable(self) -> None:
        result = EVSelectivityResult()
        result.expected_profit = 42.0
        assert result.expected_profit == 42.0


# ---------------------------------------------------------------------------
# analyze() tests
# ---------------------------------------------------------------------------


class TestAnalyze:
    def test_basic_case(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        result = analyzer.analyze(positive_edge_opportunities)
        assert result.n_total == 5
        assert result.n_qualifying > 0
        assert result.n_qualifying <= 5
        assert result.optimal_threshold >= 0.0
        assert result.expected_profit > 0.0
        assert len(result.ev_curve) > 0
        assert 0.0 < result.selectivity_score <= 1.0

    def test_all_positive_edge(
        self,
        no_decay_analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        result = no_decay_analyzer.analyze(positive_edge_opportunities)
        assert result.expected_profit > 0.0
        assert result.n_qualifying > 0

    def test_no_positive_edge(self, analyzer: EVSelectivityAnalyzer) -> None:
        opps = [
            BettingOpportunity(probability=0.30, odds=2.0, edge=-0.40),
            BettingOpportunity(probability=0.25, odds=2.0, edge=-0.50),
        ]
        result = analyzer.analyze(opps)
        # All edges are negative, so expected profit should be <= 0
        assert result.expected_profit <= 0.0

    def test_single_opportunity(self, analyzer: EVSelectivityAnalyzer) -> None:
        opps = [BettingOpportunity(probability=0.65, odds=2.0, edge=0.30)]
        result = analyzer.analyze(opps)
        assert result.n_total == 1
        assert result.n_qualifying == 1
        assert result.selectivity_score == 1.0
        assert result.expected_profit > 0.0
        assert result.profit_per_bet == result.expected_profit

    def test_many_varying_edges(self, analyzer: EVSelectivityAnalyzer) -> None:
        opps = [
            BettingOpportunity(
                probability=0.50 + i * 0.01,
                odds=2.0,
                edge=i * 0.02,
            )
            for i in range(1, 21)
        ]
        result = analyzer.analyze(opps)
        assert result.n_total == 20
        assert result.n_qualifying > 0
        assert result.optimal_threshold > 0.0
        assert result.expected_profit > 0.0
        assert result.profit_per_bet > 0.0

    def test_ev_curve_monotonic_thresholds(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        result = analyzer.analyze(positive_edge_opportunities)
        thresholds = [t for t, _ in result.ev_curve]
        # Thresholds should be non-decreasing
        for i in range(1, len(thresholds)):
            assert thresholds[i] >= thresholds[i - 1]


# ---------------------------------------------------------------------------
# compute_ev() tests
# ---------------------------------------------------------------------------


class TestComputeEV:
    def test_positive_ev(self, analyzer: EVSelectivityAnalyzer) -> None:
        opp = BettingOpportunity(probability=0.60, odds=2.0, edge=0.20, stake=100.0)
        ev = analyzer.compute_ev(opp)
        # EV = 100 * (0.60 * 2.0 - 1) = 100 * 0.20 = 20.0
        assert ev == pytest.approx(20.0)

    def test_negative_ev(self, analyzer: EVSelectivityAnalyzer) -> None:
        opp = BettingOpportunity(probability=0.30, odds=2.0, edge=-0.40, stake=100.0)
        ev = analyzer.compute_ev(opp)
        # EV = 100 * (0.30 * 2.0 - 1) = 100 * (-0.40) = -40.0
        assert ev == pytest.approx(-40.0)

    def test_zero_ev(self, analyzer: EVSelectivityAnalyzer) -> None:
        opp = BettingOpportunity(probability=0.50, odds=2.0, edge=0.0, stake=100.0)
        ev = analyzer.compute_ev(opp)
        assert ev == pytest.approx(0.0)

    def test_high_odds(self, analyzer: EVSelectivityAnalyzer) -> None:
        opp = BettingOpportunity(probability=0.15, odds=8.0, edge=0.20, stake=50.0)
        ev = analyzer.compute_ev(opp)
        # EV = 50 * (0.15 * 8.0 - 1) = 50 * 0.20 = 10.0
        assert ev == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# filter_opportunities() tests
# ---------------------------------------------------------------------------


class TestFilterOpportunities:
    def test_basic_filter(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        # Edges: 0.20, 0.10, 0.04, 0.26, 0.16
        filtered = analyzer.filter_opportunities(positive_edge_opportunities, 0.15)
        assert len(filtered) == 3  # 0.20, 0.26, 0.16

    def test_empty_result(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        filtered = analyzer.filter_opportunities(positive_edge_opportunities, 0.50)
        assert len(filtered) == 0

    def test_all_pass(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        filtered = analyzer.filter_opportunities(positive_edge_opportunities, 0.0)
        assert len(filtered) == 5

    def test_exact_threshold(self, analyzer: EVSelectivityAnalyzer) -> None:
        opps = [
            BettingOpportunity(probability=0.60, odds=2.0, edge=0.10),
            BettingOpportunity(probability=0.55, odds=2.0, edge=0.10),
        ]
        filtered = analyzer.filter_opportunities(opps, 0.10)
        assert len(filtered) == 2  # edge == threshold should pass


# ---------------------------------------------------------------------------
# EV curve tests
# ---------------------------------------------------------------------------


class TestEVCurve:
    def test_curve_length(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        result = analyzer.analyze(positive_edge_opportunities)
        assert len(result.ev_curve) == analyzer._config.n_threshold_steps

    def test_curve_custom_steps(
        self,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        config = EVSelectivityConfig(n_threshold_steps=10)
        az = EVSelectivityAnalyzer(config=config)
        result = az.analyze(positive_edge_opportunities)
        assert len(result.ev_curve) == 10

    def test_curve_has_valid_thresholds(
        self,
        analyzer: EVSelectivityAnalyzer,
        positive_edge_opportunities: list[BettingOpportunity],
    ) -> None:
        result = analyzer.analyze(positive_edge_opportunities)
        for threshold, profit in result.ev_curve:
            assert isinstance(threshold, float)
            assert isinstance(profit, float)


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_empty_list(self, analyzer: EVSelectivityAnalyzer) -> None:
        result = analyzer.analyze([])
        assert result.n_total == 0
        assert result.n_qualifying == 0
        assert result.expected_profit == 0.0
        assert result.selectivity_score == 0.0
        assert result.ev_curve == []

    def test_all_negative_edge(self, analyzer: EVSelectivityAnalyzer) -> None:
        opps = [
            BettingOpportunity(probability=0.30, odds=2.0, edge=-0.40),
            BettingOpportunity(probability=0.25, odds=2.0, edge=-0.50),
            BettingOpportunity(probability=0.35, odds=2.0, edge=-0.30),
        ]
        result = analyzer.analyze(opps)
        assert result.n_total == 3
        # With all negative edges, profit should be non-positive
        assert result.expected_profit <= 0.0

    def test_identical_edges(self, analyzer: EVSelectivityAnalyzer) -> None:
        opps = [
            BettingOpportunity(probability=0.60, odds=2.0, edge=0.20),
            BettingOpportunity(probability=0.60, odds=2.0, edge=0.20),
            BettingOpportunity(probability=0.60, odds=2.0, edge=0.20),
        ]
        result = analyzer.analyze(opps)
        assert result.n_total == 3
        assert result.expected_profit > 0.0
        # All identical => curve has 1 point
        assert len(result.ev_curve) == 1

    def test_zero_bankroll(self) -> None:
        config = EVSelectivityConfig(bankroll=0.0)
        az = EVSelectivityAnalyzer(config=config)
        opps = [BettingOpportunity(probability=0.60, odds=2.0, edge=0.20)]
        result = az.analyze(opps)
        assert result.expected_profit == 0.0

    def test_zero_kelly_fraction(self) -> None:
        config = EVSelectivityConfig(kelly_fraction=0.0)
        az = EVSelectivityAnalyzer(config=config)
        opps = [BettingOpportunity(probability=0.60, odds=2.0, edge=0.20)]
        result = az.analyze(opps)
        assert result.expected_profit == 0.0

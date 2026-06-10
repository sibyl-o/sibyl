"""Tests for ValuePortfolioBuilder, ValuePortfolioConfig, and ValuePortfolio."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.value_portfolio import (
    ValuePortfolio,
    ValuePortfolioBuilder,
    ValuePortfolioConfig,
)

# ============================================================
# Helpers
# ============================================================

SECTOR_MAP = {
    "AAPL": "Technology",
    "MSFT": "Technology",
    "GOOG": "Technology",
    "AMZN": "Consumer Discretionary",
    "JNJ": "Health Care",
    "UNH": "Health Care",
}

QUALITY_DATA = {
    "AAPL": {"piotroski_f": 7, "altman_z": 4.0},
    "MSFT": {"piotroski_f": 8, "altman_z": 5.0},
    "GOOG": {"piotroski_f": 6, "altman_z": 3.5},
    "AMZN": {"piotroski_f": 5, "altman_z": 3.0},
    "JNJ": {"piotroski_f": 7, "altman_z": 4.5},
    "UNH": {"piotroski_f": 6, "altman_z": 3.8},
}


def _scores() -> dict[str, float]:
    return {
        "AAPL": 0.90,
        "MSFT": 0.85,
        "GOOG": 0.80,
        "AMZN": 0.75,
        "JNJ": 0.70,
        "UNH": 0.65,
    }


# ============================================================
# ValuePortfolioConfig defaults
# ============================================================


class TestValuePortfolioConfig:
    def test_default_values(self) -> None:
        cfg = ValuePortfolioConfig()
        assert cfg.n_positions == 20
        assert cfg.max_sector_pct == pytest.approx(0.25)
        assert cfg.min_piotroski_f == 5
        assert cfg.min_altman_z == pytest.approx(2.0)
        assert cfg.rebalance_threshold == pytest.approx(0.15)
        assert cfg.equal_weight is True

    def test_regime_exposure_default_sizes_bear_smallest(self) -> None:
        """regime_exposure is keyed by the detector's 0=bear..2=bull
        convention, so bear (0) must get the SMALLEST exposure and bull (2)
        the largest. Guards the 2026-06-10 inverted default that gave bear
        full exposure (1.0) and bull reduced (0.5)."""
        cfg = ValuePortfolioConfig()
        assert cfg.regime_exposure[0] < cfg.regime_exposure[1] < cfg.regime_exposure[2]


# ============================================================
# Basic portfolio build
# ============================================================


class TestBuildBasic:
    def test_holdings_sum_to_one(self) -> None:
        builder = ValuePortfolioBuilder()
        portfolio = builder.build(scores=_scores(), quality_data=QUALITY_DATA)
        assert isinstance(portfolio, ValuePortfolio)
        total = sum(portfolio.holdings.values())
        assert total == pytest.approx(1.0)

    def test_n_candidates_reflects_input_size(self) -> None:
        builder = ValuePortfolioBuilder()
        portfolio = builder.build(scores=_scores())
        assert portfolio.n_candidates == 6


# ============================================================
# Quality filter
# ============================================================


class TestQualityFilter:
    def test_low_piotroski_excluded(self) -> None:
        """Ticker with piotroski_f below threshold is excluded."""
        cfg = ValuePortfolioConfig(min_piotroski_f=5, n_positions=20)
        builder = ValuePortfolioBuilder(config=cfg)
        quality = {
            "AAPL": {"piotroski_f": 7, "altman_z": 4.0},
            "MSFT": {"piotroski_f": 3, "altman_z": 5.0},  # below min 5
        }
        scores = {"AAPL": 0.90, "MSFT": 0.85}
        portfolio = builder.build(scores=scores, quality_data=quality)
        assert "MSFT" not in portfolio.holdings
        assert "MSFT" in portfolio.excluded_quality
        assert "AAPL" in portfolio.holdings

    def test_low_altman_z_excluded(self) -> None:
        """Ticker with altman_z below threshold is excluded."""
        cfg = ValuePortfolioConfig(min_altman_z=2.0, n_positions=20)
        builder = ValuePortfolioBuilder(config=cfg)
        quality = {
            "AAPL": {"piotroski_f": 7, "altman_z": 4.0},
            "GOOG": {"piotroski_f": 6, "altman_z": 1.5},  # below min 2.0
        }
        scores = {"AAPL": 0.90, "GOOG": 0.80}
        portfolio = builder.build(scores=scores, quality_data=quality)
        assert "GOOG" not in portfolio.holdings
        assert "GOOG" in portfolio.excluded_quality
        assert "AAPL" in portfolio.holdings

    def test_no_quality_data_passes(self) -> None:
        """Ticker without quality data is not filtered out."""
        cfg = ValuePortfolioConfig(min_piotroski_f=5, min_altman_z=2.0, n_positions=20)
        builder = ValuePortfolioBuilder(config=cfg)
        # MSFT has no entry in quality_data at all
        quality = {"AAPL": {"piotroski_f": 7, "altman_z": 4.0}}
        scores = {"AAPL": 0.90, "MSFT": 0.85}
        portfolio = builder.build(scores=scores, quality_data=quality)
        assert "MSFT" in portfolio.holdings
        assert "MSFT" not in portfolio.excluded_quality

    def test_none_quality_data_passes_all(self) -> None:
        """When quality_data is None, no tickers are quality-filtered."""
        builder = ValuePortfolioBuilder()
        portfolio = builder.build(scores=_scores(), quality_data=None, sector_map=SECTOR_MAP)
        assert len(portfolio.excluded_quality) == 0
        assert len(portfolio.holdings) == 6


# ============================================================
# Sector cap
# ============================================================


class TestSectorCap:
    def test_sector_cap_enforced(self) -> None:
        """max_sector_pct limits how many tickers from the same sector."""
        # n_positions=4, max_sector_pct=0.25 → max 1 per sector
        cfg = ValuePortfolioConfig(n_positions=4, max_sector_pct=0.25)
        builder = ValuePortfolioBuilder(config=cfg)
        scores = {
            "AAPL": 0.95,
            "MSFT": 0.90,
            "GOOG": 0.85,
            "AMZN": 0.80,
            "JNJ": 0.75,
            "UNH": 0.70,
        }
        sector_map = {
            "AAPL": "Technology",
            "MSFT": "Technology",
            "GOOG": "Technology",
            "AMZN": "Consumer Discretionary",
            "JNJ": "Health Care",
            "UNH": "Health Care",
        }
        portfolio = builder.build(scores=scores, sector_map=sector_map, quality_data=None)
        # Only 1 tech ticker allowed (AAPL, the highest-scored)
        tech_holdings = [t for t in portfolio.holdings if sector_map.get(t) == "Technology"]
        assert len(tech_holdings) == 1
        assert "AAPL" in tech_holdings
        # MSFT and GOOG should be excluded by sector cap
        assert "MSFT" in portfolio.excluded_sector or "GOOG" in portfolio.excluded_sector

    def test_sector_cap_spillover_fills_other_sectors(self) -> None:
        """Tickers excluded by sector cap are replaced by next-ranked from other sectors."""
        # n_positions=4, max_sector_pct=0.50 → max 2 per sector
        # 3 Tech tickers but only 2 allowed → GOOG excluded, AMZN fills slot
        cfg = ValuePortfolioConfig(n_positions=4, max_sector_pct=0.50)
        builder = ValuePortfolioBuilder(config=cfg)
        scores = {
            "AAPL": 0.95,
            "MSFT": 0.90,
            "GOOG": 0.85,
            "AMZN": 0.80,
            "JNJ": 0.75,
            "UNH": 0.70,
        }
        portfolio = builder.build(scores=scores, sector_map=SECTOR_MAP, quality_data=None)
        assert len(portfolio.holdings) == 4
        total = sum(portfolio.holdings.values())
        assert total == pytest.approx(1.0)
        # GOOG excluded by sector cap; AMZN takes the 4th slot
        assert "GOOG" in portfolio.excluded_sector
        assert "AMZN" in portfolio.holdings


# ============================================================
# Equal weight
# ============================================================


class TestEqualWeight:
    def test_equal_weight_applied(self) -> None:
        """All selected tickers get 1/n weight."""
        cfg = ValuePortfolioConfig(n_positions=20, equal_weight=True)
        builder = ValuePortfolioBuilder(config=cfg)
        scores = _scores()
        portfolio = builder.build(scores=scores, quality_data=None)
        n = len(portfolio.holdings)
        expected_weight = 1.0 / n
        for weight in portfolio.holdings.values():
            assert weight == pytest.approx(expected_weight)


# ============================================================
# Edge cases
# ============================================================


class TestEdgeCases:
    def test_empty_scores_returns_empty(self) -> None:
        builder = ValuePortfolioBuilder()
        portfolio = builder.build(scores={})
        assert portfolio.holdings == {}
        assert portfolio.scores == {}
        assert portfolio.excluded_quality == []
        assert portfolio.excluded_sector == []
        assert portfolio.n_candidates == 0

    def test_fewer_candidates_than_n_positions(self) -> None:
        """When fewer tickers exist than n_positions, all pass through."""
        cfg = ValuePortfolioConfig(n_positions=20)
        builder = ValuePortfolioBuilder(config=cfg)
        scores = {"AAPL": 0.90, "JNJ": 0.70}
        portfolio = builder.build(scores=scores, quality_data=None)
        assert len(portfolio.holdings) == 2
        total = sum(portfolio.holdings.values())
        assert total == pytest.approx(1.0)
        assert "AAPL" in portfolio.holdings
        assert "JNJ" in portfolio.holdings


# ============================================================
# should_rebalance
# ============================================================


class TestShouldRebalance:
    def test_empty_holdings_triggers_rebalance(self) -> None:
        builder = ValuePortfolioBuilder()
        assert builder.should_rebalance(current_holdings={}, new_scores=_scores()) is True

    def test_empty_scores_triggers_rebalance(self) -> None:
        builder = ValuePortfolioBuilder()
        assert builder.should_rebalance(current_holdings={"AAPL": 0.5}, new_scores={}) is True

    def test_holding_drops_in_rank_triggers_rebalance(self) -> None:
        """A current holding that falls far in rank should trigger rebalance."""
        cfg = ValuePortfolioConfig(n_positions=2, rebalance_threshold=0.15)
        builder = ValuePortfolioBuilder(config=cfg)
        current = {"AAPL": 0.50, "MSFT": 0.50}
        # AAPL was top-ranked; now it's dead last among 10 tickers
        new_scores = {
            "GOOG": 0.95,
            "AMZN": 0.90,
            "JNJ": 0.85,
            "UNH": 0.80,
            "MSFT": 0.75,
            "XOM": 0.70,
            "PG": 0.65,
            "KO": 0.60,
            "PEP": 0.55,
            "AAPL": 0.10,  # dropped to rank 10/10 → pct = 0.9
        }
        # rank_pct for AAPL = 9/10 = 0.9, threshold + n_positions/n = 0.15 + 2/10 = 0.35
        # 0.9 > 0.35 → True
        assert builder.should_rebalance(current, new_scores) is True

    def test_no_rank_drop_no_rebalance(self) -> None:
        """Holdings that remain top-ranked should not trigger rebalance."""
        cfg = ValuePortfolioConfig(n_positions=2, rebalance_threshold=0.15)
        builder = ValuePortfolioBuilder(config=cfg)
        current = {"AAPL": 0.50, "MSFT": 0.50}
        new_scores = {
            "AAPL": 0.95,  # rank 0/4 → pct 0.0
            "MSFT": 0.90,  # rank 1/4 → pct 0.25
            "GOOG": 0.80,
            "AMZN": 0.70,
        }
        # threshold + n_positions/n = 0.15 + 2/4 = 0.65
        # AAPL pct=0.0, MSFT pct=0.25 → both below 0.65 → no rebalance
        assert builder.should_rebalance(current, new_scores) is False

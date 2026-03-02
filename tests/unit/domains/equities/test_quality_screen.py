"""Tests for QualityScreen, QualityScreenConfig, QualityResult, and Piotroski F."""

from __future__ import annotations

import math

import pytest

from sibyl.domains.equities.quality_screen import (
    QualityResult,
    QualityScreen,
    QualityScreenConfig,
)


# ============================================================
# Helpers
# ============================================================


def _passing_fundamentals() -> dict:
    """Fundamentals that pass all 6 quality criteria with default config."""
    return {
        "roic": 0.15,           # >= 0.12 ✓
        "piotroski_f": 7,       # >= 6 ✓
        "pe_ratio": 18.0,       # <= 30 (fallback) ✓
        "fcf_yield": 0.05,      # > 0.0 ✓
        "altman_z": 3.5,        # >= 2.5 ✓
        "current_ratio": 1.5,   # >= 1.0 ✓
    }


def _failing_fundamentals() -> dict:
    """Fundamentals that fail all 6 quality criteria."""
    return {
        "roic": 0.05,           # < 0.12 ✗
        "piotroski_f": 3,       # < 6 ✗
        "pe_ratio": 50.0,       # > 30 (fallback) ✗
        "fcf_yield": -0.02,     # <= 0.0 ✗
        "altman_z": 1.5,        # < 2.5 ✗
        "current_ratio": 0.7,   # < 1.0 ✗
    }


# ============================================================
# QualityScreenConfig defaults
# ============================================================


class TestQualityScreenConfig:
    def test_default_values(self) -> None:
        cfg = QualityScreenConfig()
        assert cfg.min_roic == pytest.approx(0.12)
        assert cfg.min_piotroski == 6
        assert cfg.max_pe_vs_sector == pytest.approx(1.0)
        assert cfg.min_fcf_yield == pytest.approx(0.0)
        assert cfg.min_altman_z == pytest.approx(2.5)
        assert cfg.min_current_ratio == pytest.approx(1.0)

    def test_custom_thresholds(self) -> None:
        cfg = QualityScreenConfig(min_roic=0.20, min_piotroski=8, min_altman_z=3.0)
        assert cfg.min_roic == pytest.approx(0.20)
        assert cfg.min_piotroski == 8
        assert cfg.min_altman_z == pytest.approx(3.0)


# ============================================================
# QualityScreen.compute_piotroski_f (static method)
# ============================================================


class TestComputePiotroskiF:
    def test_all_positive_signals(self) -> None:
        fundamentals = {
            "roa": 0.10,                  # F1: > 0 ✓
            "fcf_yield": 0.15,            # F2: > 0 ✓ (proxy for CFO)
            "revenue_growth_yoy": 0.05,   # F3: > 0 ✓ (proxy for delta ROA)
            # F4: fcf_yield > roa → 0.15 > 0.10 ✓
            # F5-F8: unavailable → 0
            # F9: revenue_growth_yoy > 0 ✓ (proxy for delta asset turnover)
        }
        score = QualityScreen.compute_piotroski_f(fundamentals)
        assert score == 5  # F1 + F2 + F3 + F4 + F9

    def test_all_negative_signals(self) -> None:
        fundamentals = {
            "roa": -0.05,
            "fcf_yield": -0.03,
            "revenue_growth_yoy": -0.10,
        }
        score = QualityScreen.compute_piotroski_f(fundamentals)
        # F4 passes because fcf_yield (-0.03) > roa (-0.05) even when both negative
        assert score == 1

    def test_deeply_negative_all_fail(self) -> None:
        fundamentals = {
            "roa": -0.05,
            "fcf_yield": -0.10,  # worse than roa → F4 also fails
            "revenue_growth_yoy": -0.10,
        }
        score = QualityScreen.compute_piotroski_f(fundamentals)
        assert score == 0

    def test_empty_dict_returns_zero(self) -> None:
        assert QualityScreen.compute_piotroski_f({}) == 0

    def test_partial_data(self) -> None:
        # Only roa > 0 → F1 passes, everything else 0
        score = QualityScreen.compute_piotroski_f({"roa": 0.05})
        assert score == 1

    def test_f4_fcf_must_exceed_roa(self) -> None:
        # fcf_yield=0.05 < roa=0.10 → F4 fails
        fundamentals = {"roa": 0.10, "fcf_yield": 0.05, "revenue_growth_yoy": 0.01}
        score = QualityScreen.compute_piotroski_f(fundamentals)
        # F1 ✓, F2 ✓, F3 ✓, F4 ✗ (0.05 < 0.10), F9 ✓ = 4
        assert score == 4

    def test_max_possible_score_is_5(self) -> None:
        # Without prior-period data (F5-F8), max achievable is 5 (F1-F4 + F9)
        fundamentals = {
            "roa": 0.10,
            "fcf_yield": 0.20,
            "revenue_growth_yoy": 0.10,
        }
        score = QualityScreen.compute_piotroski_f(fundamentals)
        assert score == 5


# ============================================================
# QualityScreen.screen
# ============================================================


@pytest.fixture
def screen() -> QualityScreen:
    return QualityScreen()


class TestQualityScreenScreen:
    def test_all_criteria_pass(self, screen: QualityScreen) -> None:
        result = screen.screen(_passing_fundamentals())
        assert isinstance(result, QualityResult)
        assert result.passed is True
        assert result.score == 6.0

    def test_all_criteria_fail(self, screen: QualityScreen) -> None:
        result = screen.screen(_failing_fundamentals())
        assert result.passed is False
        assert result.score == 0.0

    def test_partial_pass(self, screen: QualityScreen) -> None:
        fund = {
            "roic": 0.15,           # pass
            "piotroski_f": 7,       # pass
            "pe_ratio": 50.0,       # fail (>30 fallback)
            "fcf_yield": 0.03,      # pass
            "altman_z": 1.0,        # fail (<2.5)
            "current_ratio": 1.5,   # pass
        }
        result = screen.screen(fund)
        assert result.passed is False
        assert result.score == 4.0
        assert result.criteria["roic"] is True
        assert result.criteria["piotroski_f"] is True
        assert result.criteria["pe_vs_sector"] is False
        assert result.criteria["fcf_yield"] is True
        assert result.criteria["altman_z"] is False
        assert result.criteria["current_ratio"] is True

    def test_nan_values_fail_conservatively(self, screen: QualityScreen) -> None:
        fund = {
            "roic": float("nan"),
            "pe_ratio": float("nan"),
        }
        result = screen.screen(fund)
        assert result.criteria["roic"] is False
        assert result.criteria["pe_vs_sector"] is False
        assert math.isnan(result.details["roic"])
        assert math.isnan(result.details["pe"])

    def test_missing_keys_fail_conservatively(self, screen: QualityScreen) -> None:
        result = screen.screen({})
        assert result.passed is False
        assert result.score == 0.0

    def test_sector_median_pe_used(self, screen: QualityScreen) -> None:
        fund = {**_passing_fundamentals(), "pe_ratio": 25.0}
        # With sector median = 20, pe_ratio 25 / 20 = 1.25 > 1.0 → fail
        result_fail = screen.screen(fund, sector_median_pe=20.0)
        assert result_fail.criteria["pe_vs_sector"] is False
        # With sector median = 30, pe_ratio 25 / 30 = 0.83 <= 1.0 → pass
        result_pass = screen.screen(fund, sector_median_pe=30.0)
        assert result_pass.criteria["pe_vs_sector"] is True

    def test_pe_vs_sector_ratio_in_details(self, screen: QualityScreen) -> None:
        fund = {**_passing_fundamentals(), "pe_ratio": 20.0}
        result = screen.screen(fund, sector_median_pe=25.0)
        assert "pe_vs_sector_ratio" in result.details
        assert result.details["pe_vs_sector_ratio"] == pytest.approx(0.8)

    def test_piotroski_computed_when_not_in_dict(self, screen: QualityScreen) -> None:
        fund = {
            "roic": 0.15,
            # No piotroski_f key → computed from roa/fcf_yield/revenue_growth_yoy
            "roa": 0.10,
            "fcf_yield": 0.20,
            "revenue_growth_yoy": 0.05,
            "pe_ratio": 18.0,
            "altman_z": 3.0,
            "current_ratio": 1.5,
        }
        result = screen.screen(fund)
        # Computed Piotroski = 5 (F1+F2+F3+F4+F9) < 6 → fails
        assert result.criteria["piotroski_f"] is False
        assert result.details["piotroski_f"] == 5.0

    def test_alias_keys_recognized(self, screen: QualityScreen) -> None:
        # Test with alternate key names (camelCase from fetcher)
        fund = {
            "roic": 0.15,
            "piotroskiScore": 7,       # alias for piotroski_f
            "pe": 18.0,               # alias for pe_ratio
            "fcf_yield": 0.05,
            "altmanZScore": 3.5,       # alias for altman_z
            "current_ratio": 1.5,
        }
        result = screen.screen(fund)
        assert result.passed is True


# ============================================================
# QualityScreen.screen_universe
# ============================================================


class TestScreenUniverse:
    def test_sorted_by_score_descending(self, screen: QualityScreen) -> None:
        ticker_fundamentals = {
            "GOOD": _passing_fundamentals(),
            "BAD": _failing_fundamentals(),
        }
        results = screen.screen_universe(ticker_fundamentals)
        assert len(results) == 2
        # Higher score first
        assert results[0][1].score >= results[1][1].score
        assert results[0][0] == "GOOD"

    def test_sector_map_provides_pe_medians(self, screen: QualityScreen) -> None:
        ticker_fundamentals = {
            "AAPL": {**_passing_fundamentals(), "pe_ratio": 25.0},
            "MSFT": {**_passing_fundamentals(), "pe_ratio": 15.0},
        }
        sector_map = {"AAPL": "Tech", "MSFT": "Tech"}
        results = screen.screen_universe(ticker_fundamentals, sector_map=sector_map)
        # Sector median PE = median(25, 15) = 20
        # AAPL: 25/20 = 1.25 > 1.0 → fail pe_vs_sector
        # MSFT: 15/20 = 0.75 <= 1.0 → pass pe_vs_sector
        aapl_result = next(r for t, r in results if t == "AAPL")
        msft_result = next(r for t, r in results if t == "MSFT")
        assert aapl_result.criteria["pe_vs_sector"] is False
        assert msft_result.criteria["pe_vs_sector"] is True

    def test_empty_universe(self, screen: QualityScreen) -> None:
        results = screen.screen_universe({})
        assert results == []

    def test_all_tickers_included(self, screen: QualityScreen) -> None:
        ticker_fundamentals = {
            "A": _passing_fundamentals(),
            "B": _failing_fundamentals(),
            "C": {},
        }
        results = screen.screen_universe(ticker_fundamentals)
        assert len(results) == 3

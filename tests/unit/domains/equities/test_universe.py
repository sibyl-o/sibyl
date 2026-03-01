"""Tests for EquityUniverse."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.data.universe import EquityUniverse


@pytest.fixture
def universe() -> EquityUniverse:
    return EquityUniverse()


# ------------------------------------------------------------------ #
#  Default universe                                                   #
# ------------------------------------------------------------------ #


class TestDefaultUniverse:
    def test_get_tickers_non_empty(self, universe: EquityUniverse) -> None:
        tickers = universe.get_tickers()
        assert len(tickers) > 0

    def test_contains_aapl(self, universe: EquityUniverse) -> None:
        assert "AAPL" in universe.get_tickers()

    def test_contains_msft(self, universe: EquityUniverse) -> None:
        assert "MSFT" in universe.get_tickers()

    def test_contains_brk_b(self, universe: EquityUniverse) -> None:
        assert "BRK.B" in universe.get_tickers()

    def test_returns_list_copy(self, universe: EquityUniverse) -> None:
        t1 = universe.get_tickers()
        t2 = universe.get_tickers()
        assert t1 == t2
        assert t1 is not t2  # Should be a copy


# ------------------------------------------------------------------ #
#  filter_by_sector                                                   #
# ------------------------------------------------------------------ #


class TestFilterBySector:
    def test_technology(self, universe: EquityUniverse) -> None:
        tech = universe.filter_by_sector(["Technology"])
        assert len(tech) > 0
        assert "AAPL" in tech
        assert "MSFT" in tech

    def test_healthcare(self, universe: EquityUniverse) -> None:
        health = universe.filter_by_sector(["Healthcare"])
        assert len(health) > 0
        assert "UNH" in health
        assert "JNJ" in health

    def test_multi_sector(self, universe: EquityUniverse) -> None:
        multi = universe.filter_by_sector(["Healthcare", "Financials"])
        assert "UNH" in multi
        assert "JPM" in multi

    def test_nonexistent_sector(self, universe: EquityUniverse) -> None:
        result = universe.filter_by_sector(["NonexistentSector"])
        assert result == []

    def test_empty_sectors_list(self, universe: EquityUniverse) -> None:
        result = universe.filter_by_sector([])
        assert result == []

    def test_energy_sector(self, universe: EquityUniverse) -> None:
        energy = universe.filter_by_sector(["Energy"])
        assert "XOM" in energy
        assert "CVX" in energy


# ------------------------------------------------------------------ #
#  from_config                                                        #
# ------------------------------------------------------------------ #


class TestFromConfig:
    def test_empty_config_default(self) -> None:
        u = EquityUniverse.from_config({})
        assert len(u.get_tickers()) > 0

    def test_override_tickers(self) -> None:
        u = EquityUniverse.from_config({"tickers": ["AAPL", "MSFT"]})
        assert u.get_tickers() == ["AAPL", "MSFT"]

    def test_filter_by_sectors(self) -> None:
        u = EquityUniverse.from_config({"sectors": ["Technology"]})
        tickers = u.get_tickers()
        assert "AAPL" in tickers
        # Should not contain non-tech stocks
        assert "JPM" not in tickers

    def test_tickers_overrides_sectors(self) -> None:
        # When both tickers and sectors are specified, tickers wins
        u = EquityUniverse.from_config({
            "tickers": ["AAPL"],
            "sectors": ["Financials"],
        })
        assert u.get_tickers() == ["AAPL"]

    def test_min_market_cap(self) -> None:
        # Placeholder implementation returns all tickers
        u = EquityUniverse.from_config({"min_market_cap_millions": 100_000})
        assert len(u.get_tickers()) > 0

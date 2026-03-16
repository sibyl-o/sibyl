"""Tests for EquityUniverse."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from sibyl.domains.equities.data.universe import (
    _DEFAULT_TICKERS,
    _SECTOR_MAP,
    EquityUniverse,
)


@pytest.fixture
def universe() -> EquityUniverse:
    return EquityUniverse()


# ------------------------------------------------------------------ #
#  Default universe                                                   #
# ------------------------------------------------------------------ #


class TestDefaultUniverse:
    def test_ticker_count_above_400(self, universe: EquityUniverse) -> None:
        """Full S&P 500 universe should have > 400 tickers."""
        assert len(universe.get_tickers()) > 400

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
        u = EquityUniverse.from_config(
            {
                "tickers": ["AAPL"],
                "sectors": ["Financials"],
            }
        )
        assert u.get_tickers() == ["AAPL"]

    def test_min_market_cap(self) -> None:
        u = EquityUniverse.from_config({"min_market_cap_millions": 100_000})
        assert len(u.get_tickers()) > 0


# ------------------------------------------------------------------ #
#  Sector coverage                                                    #
# ------------------------------------------------------------------ #


class TestSectorCoverage:
    def test_every_ticker_has_sector(self) -> None:
        """Every ticker in _DEFAULT_TICKERS must appear in _SECTOR_MAP."""
        unmapped = [t for t in _DEFAULT_TICKERS if t not in _SECTOR_MAP]
        assert unmapped == [], f"Unmapped tickers: {unmapped}"

    def test_all_11_gics_sectors(self, universe: EquityUniverse) -> None:
        sectors = set(universe.sector_map.values())
        expected = {
            "Information Technology",
            "Financials",
            "Health Care",
            "Consumer Discretionary",
            "Communication Services",
            "Industrials",
            "Consumer Staples",
            "Energy",
            "Utilities",
            "Real Estate",
            "Materials",
        }
        assert sectors == expected

    def test_gics_name_with_alias(self, universe: EquityUniverse) -> None:
        """Legacy 'Technology' alias resolves to 'Information Technology'."""
        old_style = universe.filter_by_sector(["Technology"])
        new_style = universe.filter_by_sector(["Information Technology"])
        assert old_style == new_style
        assert len(old_style) > 0


# ------------------------------------------------------------------ #
#  filter_by_market_cap (real implementation)                         #
# ------------------------------------------------------------------ #


class TestFilterByMarketCap:
    def test_no_data_dir_returns_full_universe(self, universe: EquityUniverse) -> None:
        """Missing data_dir falls back to full universe."""
        result = universe.filter_by_market_cap(
            100_000,
            data_dir="/nonexistent/path",
        )
        assert result == universe.get_tickers()

    def test_filters_based_on_parquet(self, tmp_path: Path) -> None:
        """Tickers below the cap threshold are excluded."""
        fundamentals_dir = tmp_path / "fundamentals"
        fundamentals_dir.mkdir()

        # AAPL: 3T market cap → above 1T threshold
        pd.DataFrame({"mktCap": [3_000_000_000_000]}).to_parquet(
            fundamentals_dir / "AAPL.parquet",
            index=False,
        )
        # TINY: 500M market cap → below 1T threshold
        pd.DataFrame({"mktCap": [500_000_000]}).to_parquet(
            fundamentals_dir / "TINY.parquet",
            index=False,
        )

        u = EquityUniverse(tickers=["AAPL", "TINY", "NODATA"])
        result = u.filter_by_market_cap(1_000_000, data_dir=str(tmp_path))

        assert "AAPL" in result
        assert "TINY" not in result
        # NODATA has no parquet — fail-open, included
        assert "NODATA" in result

    def test_empty_parquet_included(self, tmp_path: Path) -> None:
        """Empty parquet file → ticker is included (fail-open)."""
        fundamentals_dir = tmp_path / "fundamentals"
        fundamentals_dir.mkdir()
        pd.DataFrame({"mktCap": pd.Series([], dtype=float)}).to_parquet(
            fundamentals_dir / "EMPT.parquet",
            index=False,
        )

        u = EquityUniverse(tickers=["EMPT"])
        result = u.filter_by_market_cap(100, data_dir=str(tmp_path))
        assert "EMPT" in result

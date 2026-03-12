"""Tests for EquitiesMarketScanner."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.equities.data.universe import EquityUniverse
from sibyl.domains.equities.scanner import (
    EquitiesMarketScanner,
    ScannerConfig,
    ScanResult,
    ScanSummary,
)


# ------------------------------------------------------------------ #
#  ScanResult / ScanSummary dataclasses                               #
# ------------------------------------------------------------------ #


class TestScanResult:
    def test_defaults(self) -> None:
        r = ScanResult(ticker="AAPL")
        assert r.ticker == "AAPL"
        assert r.has_prices is False
        assert r.has_fundamentals is False
        assert r.has_analysis is False


class TestScanSummary:
    def test_tickers_needing_analysis(self) -> None:
        results = [
            ScanResult(ticker="AAPL", has_analysis=True, analysis_stale=False),
            ScanResult(ticker="MSFT", has_analysis=False, analysis_stale=False),
            ScanResult(ticker="GOOGL", has_analysis=True, analysis_stale=True),
        ]
        summary = ScanSummary(total_tickers=3, results=results)
        needing = summary.tickers_needing_analysis()
        assert "MSFT" in needing
        assert "GOOGL" in needing
        assert "AAPL" not in needing

    def test_ready_tickers(self) -> None:
        results = [
            ScanResult(ticker="AAPL", has_prices=True, has_fundamentals=True),
            ScanResult(ticker="MSFT", has_prices=True, has_fundamentals=False),
            ScanResult(ticker="GOOGL", has_prices=False, has_fundamentals=True),
        ]
        summary = ScanSummary(total_tickers=3, results=results)
        ready = summary.ready_tickers()
        assert ready == ["AAPL"]


# ------------------------------------------------------------------ #
#  EquitiesMarketScanner                                              #
# ------------------------------------------------------------------ #


class TestScanner:
    def test_scan_returns_summary(self, tmp_path) -> None:
        config = ScannerConfig(data_dir=str(tmp_path / "data"))
        universe = EquityUniverse(tickers=["AAPL", "MSFT"])
        scanner = EquitiesMarketScanner(config=config, universe=universe)

        summary = scanner.scan()
        assert isinstance(summary, ScanSummary)
        assert summary.total_tickers == 2

    def test_scan_no_data_yields_zeros(self, tmp_path) -> None:
        config = ScannerConfig(data_dir=str(tmp_path / "data"))
        universe = EquityUniverse(tickers=["AAPL"])
        scanner = EquitiesMarketScanner(config=config, universe=universe)

        summary = scanner.scan()
        assert summary.with_prices == 0
        assert summary.with_fundamentals == 0
        assert summary.ready_for_prediction == 0

    def test_scan_counts_prices(self, tmp_path) -> None:
        data_dir = tmp_path / "data"

        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore(data_dir=str(data_dir))
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "open": [150.0],
                "high": [155.0],
                "low": [148.0],
                "close": [153.0],
                "volume": [1e6],
                "vwap": [152.0],
            }
        )
        store.save_prices("AAPL", df)

        config = ScannerConfig(data_dir=str(data_dir))
        universe = EquityUniverse(tickers=["AAPL", "MSFT"])
        scanner = EquitiesMarketScanner(config=config, universe=universe)

        summary = scanner.scan()
        assert summary.with_prices == 1

    def test_scan_empty_universe(self, tmp_path) -> None:
        config = ScannerConfig(data_dir=str(tmp_path / "data"))
        universe = EquityUniverse(tickers=[])
        scanner = EquitiesMarketScanner(config=config, universe=universe)

        summary = scanner.scan()
        assert summary.total_tickers == 0
        assert summary.results == []

    def test_scan_respects_max_tickers(self, tmp_path) -> None:
        config = ScannerConfig(
            data_dir=str(tmp_path / "data"),
            max_tickers=2,
        )
        universe = EquityUniverse(tickers=["AAPL", "MSFT", "GOOGL", "AMZN"])
        scanner = EquitiesMarketScanner(config=config, universe=universe)

        summary = scanner.scan()
        assert summary.total_tickers == 2

    def test_scan_sector_filter(self, tmp_path) -> None:
        config = ScannerConfig(
            data_dir=str(tmp_path / "data"),
            sectors=["Energy"],
        )
        scanner = EquitiesMarketScanner(config=config)

        summary = scanner.scan()
        # Only energy tickers (full S&P 500 energy sector)
        from sibyl.domains.equities.data.universe import EquityUniverse

        energy_tickers = set(EquityUniverse().filter_by_sector(["Energy"]))
        for result in summary.results:
            assert result.ticker in energy_tickers

    def test_ready_for_prediction_requires_both(self, tmp_path) -> None:
        data_dir = tmp_path / "data"

        from sibyl.domains.equities.data.store import EquityDataStore

        store = EquityDataStore(data_dir=str(data_dir))

        # AAPL has prices only
        store.save_prices(
            "AAPL",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-01-01"], utc=True),
                    "open": [150.0],
                    "high": [155.0],
                    "low": [148.0],
                    "close": [153.0],
                    "volume": [1e6],
                    "vwap": [152.0],
                }
            ),
        )

        # MSFT has both prices and fundamentals
        store.save_prices(
            "MSFT",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-01-01"], utc=True),
                    "open": [350.0],
                    "high": [355.0],
                    "low": [348.0],
                    "close": [353.0],
                    "volume": [2e6],
                    "vwap": [352.0],
                }
            ),
        )
        store.save_fundamentals(
            "MSFT",
            pd.DataFrame(
                {
                    "date": pd.to_datetime(["2026-01-01"], utc=True),
                    "pe": [30.0],
                    "pb": [10.0],
                    "ps": [12.0],
                    "ev_ebitda": [20.0],
                    "roe": [0.4],
                    "roa": [0.2],
                    "debt_to_equity": [0.5],
                    "current_ratio": [1.8],
                    "gross_margin": [0.7],
                    "operating_margin": [0.4],
                    "net_margin": [0.35],
                    "dividend_yield": [0.008],
                    "payout_ratio": [0.25],
                }
            ),
        )

        config = ScannerConfig(data_dir=str(data_dir))
        universe = EquityUniverse(tickers=["AAPL", "MSFT"])
        scanner = EquitiesMarketScanner(config=config, universe=universe)

        summary = scanner.scan()
        assert summary.ready_for_prediction == 1
        assert summary.ready_tickers() == ["MSFT"]

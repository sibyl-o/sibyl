"""Tests for equities contract generator."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.equities.contract_generator import generate_equities_contracts


class TestGenerateEquitiesContracts:
    def test_returns_list(self) -> None:
        """Scanner results are returned as a list of tickers."""
        mock_summary = MagicMock()
        mock_summary.ready_tickers.return_value = ["AAPL", "MSFT", "GOOG"]
        mock_summary.total_tickers = 100

        mock_scanner = MagicMock()
        mock_scanner.scan.return_value = mock_summary

        with patch(
            "sibyl.domains.equities.scanner.EquitiesMarketScanner",
            return_value=mock_scanner,
        ):
            result = generate_equities_contracts(data_dir="data/equities")

        assert result == ["AAPL", "MSFT", "GOOG"]

    def test_respects_max_tickers(self) -> None:
        """Output is truncated to max_tickers."""
        mock_summary = MagicMock()
        mock_summary.ready_tickers.return_value = [
            "AAPL",
            "MSFT",
            "GOOG",
            "AMZN",
            "META",
        ]
        mock_summary.total_tickers = 100

        mock_scanner = MagicMock()
        mock_scanner.scan.return_value = mock_summary

        with patch(
            "sibyl.domains.equities.scanner.EquitiesMarketScanner",
            return_value=mock_scanner,
        ):
            result = generate_equities_contracts(
                data_dir="data/equities",
                max_tickers=3,
            )

        assert len(result) == 3
        assert result == ["AAPL", "MSFT", "GOOG"]

    def test_empty_when_no_data(self) -> None:
        """Empty scanner results → empty list."""
        mock_summary = MagicMock()
        mock_summary.ready_tickers.return_value = []
        mock_summary.total_tickers = 0

        mock_scanner = MagicMock()
        mock_scanner.scan.return_value = mock_summary

        with patch(
            "sibyl.domains.equities.scanner.EquitiesMarketScanner",
            return_value=mock_scanner,
        ):
            result = generate_equities_contracts(data_dir="data/equities")

        assert result == []

    def test_returns_empty_on_exception(self) -> None:
        """Scanner exception → empty list (graceful fallback)."""
        mock_scanner = MagicMock()
        mock_scanner.scan.side_effect = RuntimeError("scan failed")

        with patch(
            "sibyl.domains.equities.scanner.EquitiesMarketScanner",
            return_value=mock_scanner,
        ):
            result = generate_equities_contracts(data_dir="data/equities")

        assert result == []

    def test_passes_data_dir_to_config(self) -> None:
        """data_dir is forwarded to ScannerConfig."""
        mock_summary = MagicMock()
        mock_summary.ready_tickers.return_value = []
        mock_summary.total_tickers = 0

        mock_scanner = MagicMock()
        mock_scanner.scan.return_value = mock_summary

        with (
            patch(
                "sibyl.domains.equities.scanner.EquitiesMarketScanner",
                return_value=mock_scanner,
            ),
            patch(
                "sibyl.domains.equities.scanner.ScannerConfig",
            ) as mock_config_cls,
        ):
            mock_config_cls.return_value = MagicMock()
            generate_equities_contracts(data_dir="/custom/path")
            mock_config_cls.assert_called_once_with(data_dir="/custom/path")

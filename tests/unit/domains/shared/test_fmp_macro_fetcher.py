"""Tests for FMPMacroFetcher."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher


@pytest.fixture
def fetcher() -> FMPMacroFetcher:
    return FMPMacroFetcher(cache_ttl=3600)


class TestFetchSectorPerformance:
    def test_no_api_key_returns_none(self, fetcher: FMPMacroFetcher) -> None:
        with patch.dict("os.environ", {}, clear=True):
            assert fetcher.fetch_sector_performance() is None

    def test_parses_response(self, fetcher: FMPMacroFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"sector": "Technology", "changesPercentage": "1.23%"},
            {"sector": "Healthcare", "changesPercentage": "-0.45%"},
        ]

        with (
            patch.dict("os.environ", {"FMP_API_KEY": "test"}),
            patch("sibyl.domains.shared.fmp_macro_fetcher.httpx") as mock_httpx,
        ):
            mock_httpx.get.return_value = mock_resp
            result = fetcher.fetch_sector_performance()

        assert result is not None
        assert abs(result["Technology"] - 0.0123) < 1e-6
        assert abs(result["Healthcare"] - (-0.0045)) < 1e-6

    def test_cache_returns_cached(self, fetcher: FMPMacroFetcher) -> None:
        # Pre-populate cache
        import time

        fetcher._cache["sector_perf"] = (
            time.monotonic(),
            {"Technology": 0.01},
        )
        result = fetcher.fetch_sector_performance()
        assert result == {"Technology": 0.01}


class TestFetchMarketRiskPremium:
    def test_no_api_key_returns_none(self, fetcher: FMPMacroFetcher) -> None:
        with patch.dict("os.environ", {}, clear=True):
            assert fetcher.fetch_market_risk_premium() is None

    def test_parses_us_entry(self, fetcher: FMPMacroFetcher) -> None:
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {"country": "Japan", "totalEquityRiskPremium": 6.0},
            {"country": "United States", "totalEquityRiskPremium": 5.5},
        ]

        with (
            patch.dict("os.environ", {"FMP_API_KEY": "test"}),
            patch("sibyl.domains.shared.fmp_macro_fetcher.httpx") as mock_httpx,
        ):
            mock_httpx.get.return_value = mock_resp
            result = fetcher.fetch_market_risk_premium()

        assert result is not None
        assert abs(result - 0.055) < 1e-6


class TestSectorRotationScore:
    def test_none_input_returns_none(self, fetcher: FMPMacroFetcher) -> None:
        assert fetcher.compute_sector_rotation_score(None) is None

    def test_too_few_sectors_returns_none(self, fetcher: FMPMacroFetcher) -> None:
        assert fetcher.compute_sector_rotation_score({"Tech": 0.01}) is None

    def test_hawkish_pattern(self, fetcher: FMPMacroFetcher) -> None:
        # Energy up, Tech down → positive (hawkish)
        sectors = {
            "Energy": 0.02,
            "Financials": 0.015,
            "Technology": -0.01,
            "Utilities": -0.005,
        }
        score = fetcher.compute_sector_rotation_score(sectors)
        assert score is not None
        assert score > 0  # Hawkish pattern

    def test_dovish_pattern(self, fetcher: FMPMacroFetcher) -> None:
        # Tech up, Energy down → negative (dovish)
        sectors = {
            "Technology": 0.02,
            "Real Estate": 0.015,
            "Energy": -0.01,
            "Financials": -0.005,
        }
        score = fetcher.compute_sector_rotation_score(sectors)
        assert score is not None
        assert score < 0  # Dovish pattern

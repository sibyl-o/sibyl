"""Tests for FRED-based nowcast fallbacks."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.economics.data.nowcast_fetcher import NowcastFetcher


def _make_fred_series(values: list[float], freq: str = "D") -> pd.DataFrame:
    """Create a minimal FRED-like DataFrame."""
    dates = pd.date_range("2024-01-01", periods=len(values), freq=freq)
    return pd.DataFrame({"timestamp": dates, "value": values})


class TestGDPNowFredProxy:
    def test_basic_derivation(self):
        macro = {
            "IPMAN": _make_fred_series([100.0, 100.5, 101.0], freq="MS"),
            "ICSA": _make_fred_series(
                [220.0, 215.0, 210.0, 205.0, 200.0, 195.0, 190.0, 185.0],
                freq="W",
            ),
            "DGS10": _make_fred_series([4.2, 4.3], freq="D"),
            "DGS2": _make_fred_series([3.8, 3.9], freq="D"),
        }
        fetcher = NowcastFetcher()
        result = fetcher.get_gdpnow_from_fred(macro)
        assert result is not None
        assert result.source == "gdpnow_fred_proxy"
        assert isinstance(result.estimate, float)
        # Should be in a reasonable GDP range (not wildly off from 2%)
        assert -5.0 < result.estimate < 10.0

    def test_returns_none_without_macro(self):
        fetcher = NowcastFetcher()
        assert fetcher.get_gdpnow_from_fred(None) is None

    def test_returns_none_insufficient_data(self):
        fetcher = NowcastFetcher()
        macro = {"IPMAN": _make_fred_series([100.0])}
        assert fetcher.get_gdpnow_from_fred(macro) is None

    def test_caches_result(self):
        macro = {
            "IPMAN": _make_fred_series([100.0, 100.5, 101.0], freq="MS"),
        }
        fetcher = NowcastFetcher()
        result = fetcher.get_gdpnow_from_fred(macro)
        assert result is not None
        # Should be cached
        cached = fetcher._check_cache("gdpnow")
        assert cached is not None
        assert cached.estimate == result.estimate


class TestCPINowFredProxy:
    def test_basic_derivation(self):
        # 13 months of CPI data with ~3% annual inflation
        base = 300.0
        vals = [base * (1 + 0.03 * i / 12) for i in range(14)]
        macro = {"CPIAUCSL": _make_fred_series(vals, freq="MS")}

        fetcher = NowcastFetcher()
        result = fetcher.get_cpinow_from_fred(macro)
        assert result is not None
        assert result.source == "cpinow_fred_proxy"
        assert isinstance(result.estimate, float)
        # Should be approximately 3% (with some acceleration adjustment)
        assert 1.0 < result.estimate < 6.0

    def test_returns_none_without_macro(self):
        fetcher = NowcastFetcher()
        assert fetcher.get_cpinow_from_fred(None) is None

    def test_returns_none_insufficient_data(self):
        fetcher = NowcastFetcher()
        macro = {"CPIAUCSL": _make_fred_series([300.0] * 5, freq="MS")}
        assert fetcher.get_cpinow_from_fred(macro) is None

    def test_previous_is_yoy(self):
        base = 300.0
        vals = [base * (1 + 0.025 * i / 12) for i in range(14)]
        macro = {"CPIAUCSL": _make_fred_series(vals, freq="MS")}

        fetcher = NowcastFetcher()
        result = fetcher.get_cpinow_from_fred(macro)
        assert result is not None
        assert result.previous is not None
        assert 1.0 < result.previous < 5.0


class TestGetAllWithFallback:
    def test_uses_fred_when_api_fails(self):
        base = 300.0
        cpi_vals = [base * (1 + 0.03 * i / 12) for i in range(14)]
        macro = {
            "CPIAUCSL": _make_fred_series(cpi_vals, freq="MS"),
            "IPMAN": _make_fred_series([100.0, 100.5, 101.0], freq="MS"),
        }

        fetcher = NowcastFetcher()
        results = fetcher.get_all_with_fallback(macro=macro)

        # Should have at least one FRED-derived result
        has_fred = any(
            r.source.endswith("_fred_proxy") for r in results.values()
        )
        assert has_fred

    def test_no_macro_returns_api_results_only(self):
        fetcher = NowcastFetcher()
        results = fetcher.get_all_with_fallback(macro=None)
        # Without macro data, FRED fallbacks can't run
        # API results depend on network — just verify it doesn't crash
        assert isinstance(results, dict)

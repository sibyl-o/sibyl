"""Tests for nowcast fetcher (GDPNow + CPI Nowcast)."""

from __future__ import annotations

import time

import pytest

from sibyl.domains.economics.data.nowcast_fetcher import NowcastData, NowcastFetcher


class TestNowcastData:
    def test_dataclass_creation(self):
        d = NowcastData(source="gdpnow", estimate=2.5, previous=2.3, as_of_date="2026-02-15")
        assert d.source == "gdpnow"
        assert d.estimate == 2.5
        assert d.previous == 2.3

    def test_defaults(self):
        d = NowcastData(source="cpinow", estimate=3.0)
        assert d.previous is None
        assert d.as_of_date == ""


class TestNowcastFetcher:
    @pytest.fixture
    def fetcher(self):
        return NowcastFetcher(cache_ttl_seconds=60)

    def test_cache_stores_result(self, fetcher):
        data = NowcastData(source="gdpnow", estimate=2.5)
        fetcher._set_cache("gdpnow", data)
        cached = fetcher._check_cache("gdpnow")
        assert cached is not None
        assert cached.estimate == 2.5

    def test_cache_miss(self, fetcher):
        assert fetcher._check_cache("gdpnow") is None

    def test_cache_expiry(self):
        fetcher = NowcastFetcher(cache_ttl_seconds=0)  # Immediate expiry
        data = NowcastData(source="gdpnow", estimate=2.5)
        fetcher._set_cache("gdpnow", data)
        # With 0s TTL, should expire immediately
        import time

        time.sleep(0.01)
        assert fetcher._check_cache("gdpnow") is None

    def test_clear_cache(self, fetcher):
        data = NowcastData(source="gdpnow", estimate=2.5)
        fetcher._set_cache("gdpnow", data)
        fetcher.clear_cache()
        assert fetcher._check_cache("gdpnow") is None

    def test_get_all_returns_dict(self, fetcher):
        # Without network, should return empty dict
        result = fetcher.get_all()
        assert isinstance(result, dict)


class TestParseGDPNow:
    def test_parse_list_format(self):
        data = [
            {"forecast": 2.3, "date": "2026-02-01"},
            {"forecast": 2.5, "date": "2026-02-15"},
        ]
        result = NowcastFetcher._parse_gdpnow(data)
        assert result is not None
        assert result.estimate == 2.5
        assert result.previous == 2.3
        assert result.source == "gdpnow"

    def test_parse_dict_format(self):
        data = {"forecast": 2.8, "date": "2026-02-15"}
        result = NowcastFetcher._parse_gdpnow(data)
        assert result is not None
        assert result.estimate == 2.8

    def test_parse_empty_list(self):
        result = NowcastFetcher._parse_gdpnow([])
        assert result is None

    def test_parse_estimate_key(self):
        data = [{"estimate": 3.0, "forecastDate": "2026-02-15"}]
        result = NowcastFetcher._parse_gdpnow(data)
        assert result is not None
        assert result.estimate == 3.0

    def test_parse_invalid_data(self):
        result = NowcastFetcher._parse_gdpnow("not a dict or list")
        assert result is None


class TestParseCPINow:
    def test_parse_dict_format(self):
        data = {"cpiInflation": 3.1, "date": "2026-02-15"}
        result = NowcastFetcher._parse_cpinow(data)
        assert result is not None
        assert result.estimate == 3.1
        assert result.source == "cpinow"

    def test_parse_list_format(self):
        data = [
            {"headline": 3.0, "asOf": "2026-02-01"},
            {"headline": 3.1, "asOf": "2026-02-15"},
        ]
        result = NowcastFetcher._parse_cpinow(data)
        assert result is not None
        assert result.estimate == 3.1
        assert result.previous == 3.0

    def test_parse_empty(self):
        assert NowcastFetcher._parse_cpinow([]) is None
        # Empty dict → estimate=0.0 (fallback default), not None
        result = NowcastFetcher._parse_cpinow({})
        assert result is not None
        assert result.estimate == 0.0

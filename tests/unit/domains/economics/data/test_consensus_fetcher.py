"""Tests for consensus estimate fetcher."""

from __future__ import annotations

import time

import pytest

from sibyl.domains.economics.data.consensus_fetcher import (
    _FORECAST_ERROR_STD,
    ConsensusEstimate,
    ConsensusFetcher,
)


class TestConsensusEstimate:
    def test_dataclass_creation(self):
        e = ConsensusEstimate(indicator="CPI", estimate=3.2, prior_actual=3.0, source="fmp")
        assert e.indicator == "CPI"
        assert e.estimate == 3.2
        assert e.prior_actual == 3.0
        assert e.source == "fmp"

    def test_defaults(self):
        e = ConsensusEstimate(indicator="GDP", estimate=2.8, prior_actual=2.5)
        assert e.source == ""


class TestForecastErrorStd:
    def test_core_indicators_present(self):
        for ind in ["CPI", "GDP", "PAYROLLS", "RATE_CUTS", "UNEMPLOYMENT"]:
            assert ind in _FORECAST_ERROR_STD
            assert _FORECAST_ERROR_STD[ind] > 0

    def test_expanded_indicators_present(self):
        for ind in ["PPI", "ISM_MFG", "ISM_SVC", "HOUSING", "CONSUMER_CONF", "JOBLESS", "DURABLE"]:
            assert ind in _FORECAST_ERROR_STD
            assert _FORECAST_ERROR_STD[ind] > 0

    def test_std_reasonable_ranges(self):
        assert _FORECAST_ERROR_STD["CPI"] < 1.0  # CPI error < 100bp
        assert _FORECAST_ERROR_STD["PAYROLLS"] > 10.0  # NFP error > 10K
        assert _FORECAST_ERROR_STD["PPI"] < 1.0  # PPI error < 100bp
        assert _FORECAST_ERROR_STD["ISM_MFG"] > 0.5  # PMI error > 0.5pt
        assert _FORECAST_ERROR_STD["HOUSING"] > 10.0  # Housing starts > 10K
        assert _FORECAST_ERROR_STD["JOBLESS"] > 5.0  # Claims > 5K

    def test_total_indicator_count(self):
        assert len(_FORECAST_ERROR_STD) == 14


class TestConsensusFetcher:
    @pytest.fixture
    def fetcher(self):
        return ConsensusFetcher(cache_ttl_seconds=60)

    def test_config_override_takes_priority(self, fetcher):
        result = fetcher.get_consensus("CPI", config_estimate=3.2, config_prior=3.0)
        assert result is not None
        assert result.estimate == 3.2
        assert result.prior_actual == 3.0
        assert result.source == "config"

    def test_config_estimate_without_prior(self, fetcher):
        result = fetcher.get_consensus("CPI", config_estimate=3.2)
        assert result is not None
        assert result.prior_actual == 0.0  # Default when config_prior is None

    def test_returns_none_without_api_key(self, fetcher, monkeypatch):
        # No FMP_API_KEY set, no cache → should return None
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        result = fetcher.get_consensus("CPI")
        assert result is None

    def test_cache_stores_result(self, fetcher):
        data = ConsensusEstimate(indicator="CPI", estimate=3.1, prior_actual=2.9, source="fmp")
        fetcher._set_cache("CPI", data)
        cached = fetcher._check_cache("CPI")
        assert cached is not None
        assert cached.estimate == 3.1

    def test_cache_miss(self, fetcher):
        assert fetcher._check_cache("CPI") is None

    def test_cache_expiry(self):
        fetcher = ConsensusFetcher(cache_ttl_seconds=0)
        data = ConsensusEstimate(indicator="CPI", estimate=3.1, prior_actual=2.9)
        fetcher._set_cache("CPI", data)
        time.sleep(0.01)
        assert fetcher._check_cache("CPI") is None

    def test_clear_cache(self, fetcher):
        data = ConsensusEstimate(indicator="CPI", estimate=3.1, prior_actual=2.9)
        fetcher._set_cache("CPI", data)
        fetcher.clear_cache()
        assert fetcher._check_cache("CPI") is None


class TestSurpriseZ:
    @pytest.fixture
    def fetcher(self):
        return ConsensusFetcher()

    def test_positive_surprise(self, fetcher):
        # CPI actual 3.3, consensus 3.2, std 0.10 → z = 1.0
        z = fetcher.compute_surprise_z("CPI", actual=3.3, consensus=3.2)
        assert abs(z - 1.0) < 0.01

    def test_negative_surprise(self, fetcher):
        z = fetcher.compute_surprise_z("CPI", actual=3.1, consensus=3.2)
        assert abs(z - (-1.0)) < 0.01

    def test_no_surprise(self, fetcher):
        z = fetcher.compute_surprise_z("CPI", actual=3.2, consensus=3.2)
        assert abs(z) < 0.01

    def test_unknown_indicator_uses_default_std(self, fetcher):
        # Unknown indicator → std=1.0
        z = fetcher.compute_surprise_z("UNKNOWN", actual=5.0, consensus=3.0)
        assert abs(z - 2.0) < 0.01

    def test_payrolls_surprise(self, fetcher):
        # Payrolls: std=75K, miss by 150K → z=2.0
        z = fetcher.compute_surprise_z("PAYROLLS", actual=350.0, consensus=200.0)
        assert abs(z - 2.0) < 0.01


class TestRevisionDirection:
    @pytest.fixture
    def fetcher(self):
        return ConsensusFetcher()

    def test_revised_up(self, fetcher):
        d = fetcher.compute_revision_direction(prior_actual=3.3, prior_consensus=3.2)
        assert d == 1.0

    def test_revised_down(self, fetcher):
        d = fetcher.compute_revision_direction(prior_actual=3.1, prior_consensus=3.2)
        assert d == -1.0

    def test_no_revision(self, fetcher):
        d = fetcher.compute_revision_direction(prior_actual=3.2, prior_consensus=3.2)
        assert d == 0.0

    def test_no_prior_consensus(self, fetcher):
        d = fetcher.compute_revision_direction(prior_actual=3.2, prior_consensus=None)
        assert d == 0.0


class TestParseFmpEvents:
    def test_parse_matching_event(self):
        events = [
            {
                "event": "Consumer Price Index (CPI)",
                "country": "US",
                "estimate": 3.2,
                "previous": 3.1,
            },
        ]
        result = ConsensusFetcher._parse_fmp_events("CPI", events, ["CPI", "Consumer Price Index"])
        assert result is not None
        assert result.estimate == 3.2
        assert result.prior_actual == 3.1
        assert result.source == "fmp"

    def test_parse_no_matching_event(self):
        events = [
            {"event": "GDP Quarterly", "country": "US", "estimate": 2.5},
        ]
        result = ConsensusFetcher._parse_fmp_events("CPI", events, ["CPI"])
        assert result is None

    def test_parse_non_us_event_skipped(self):
        events = [
            {"event": "CPI", "country": "UK", "estimate": 3.0},
        ]
        result = ConsensusFetcher._parse_fmp_events("CPI", events, ["CPI"])
        assert result is None

    def test_parse_missing_estimate(self):
        events = [
            {"event": "CPI", "country": "US", "previous": 3.0},  # No estimate
        ]
        result = ConsensusFetcher._parse_fmp_events("CPI", events, ["CPI"])
        assert result is None

    def test_parse_empty_list(self):
        assert ConsensusFetcher._parse_fmp_events("CPI", [], ["CPI"]) is None

    def test_parse_non_list(self):
        assert ConsensusFetcher._parse_fmp_events("CPI", "bad", ["CPI"]) is None

    def test_parse_no_previous(self):
        events = [
            {"event": "CPI data", "country": "US", "estimate": 3.2},
        ]
        result = ConsensusFetcher._parse_fmp_events("CPI", events, ["CPI"])
        assert result is not None
        assert result.prior_actual == 0.0

    def test_parse_ppi_event(self):
        events = [
            {
                "event": "Producer Price Index (PPI)",
                "country": "US",
                "estimate": 2.5,
                "previous": 2.3,
            },
        ]
        result = ConsensusFetcher._parse_fmp_events(
            "PPI",
            events,
            ["PPI", "Producer Price Index"],
        )
        assert result is not None
        assert result.estimate == 2.5
        assert result.indicator == "PPI"

    def test_parse_ism_manufacturing(self):
        events = [
            {"event": "ISM Manufacturing PMI", "country": "US", "estimate": 52.0, "previous": 51.5},
        ]
        result = ConsensusFetcher._parse_fmp_events(
            "ISM_MFG",
            events,
            ["ISM Manufacturing", "ISM Manufacturing PMI"],
        )
        assert result is not None
        assert result.estimate == 52.0

    def test_parse_jobless_claims(self):
        events = [
            {
                "event": "Initial Jobless Claims",
                "country": "US",
                "estimate": 220.0,
                "previous": 215.0,
            },
        ]
        result = ConsensusFetcher._parse_fmp_events(
            "JOBLESS",
            events,
            ["Initial Jobless Claims", "Jobless Claims"],
        )
        assert result is not None
        assert result.estimate == 220.0


class TestNewIndicatorSurpriseZ:
    @pytest.fixture
    def fetcher(self):
        return ConsensusFetcher()

    def test_ppi_surprise(self, fetcher):
        # PPI: std=0.15, miss by 0.30 → z=2.0
        z = fetcher.compute_surprise_z("PPI", actual=2.8, consensus=2.5)
        assert abs(z - 2.0) < 0.01

    def test_ism_surprise(self, fetcher):
        # ISM_MFG: std=1.5, miss by 3.0 → z=2.0
        z = fetcher.compute_surprise_z("ISM_MFG", actual=55.0, consensus=52.0)
        assert abs(z - 2.0) < 0.01

    def test_jobless_surprise(self, fetcher):
        # JOBLESS: std=15K, miss by 30K → z=2.0
        z = fetcher.compute_surprise_z("JOBLESS", actual=250.0, consensus=220.0)
        assert abs(z - 2.0) < 0.01

    def test_housing_surprise(self, fetcher):
        # HOUSING: std=50K, miss by 100K → z=2.0
        z = fetcher.compute_surprise_z("HOUSING", actual=1500.0, consensus=1400.0)
        assert abs(z - 2.0) < 0.01

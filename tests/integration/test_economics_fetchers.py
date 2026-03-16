"""Integration tests for economics data fetchers against live APIs.

These tests hit real external endpoints and verify that the fetchers
can parse actual responses. They are tagged @pytest.mark.integration
and excluded from the default test suite.

Endpoint status as of 2026-03-01:
- GDPNow (Atlanta Fed): URL changed, cktool API removed → returns None
- CPI Nowcast (Cleveland Fed): URL changed, inflnow API removed → returns None
- FedWatch (CME): Blocks non-browser requests → returns None
- Consensus (FMP): Legacy endpoint, requires pre-Aug-2025 key → returns None
- Fed Statements (federalreserve.gov): Working ✓

These tests serve as canary monitors — when an endpoint comes back
online or a new URL is discovered, the corresponding xfail test will
start passing and can be promoted to required.
"""

from __future__ import annotations

import pytest

from sibyl.domains.economics.data.consensus_fetcher import ConsensusFetcher
from sibyl.domains.economics.data.fed_statement_fetcher import FedStatementFetcher
from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher
from sibyl.domains.economics.data.nowcast_fetcher import NowcastFetcher

pytestmark = pytest.mark.integration


class TestNowcastFetcherLive:
    """Test NowcastFetcher against Atlanta Fed and Cleveland Fed APIs."""

    @pytest.mark.xfail(reason="Atlanta Fed cktool API removed ~2025", strict=False)
    def test_gdpnow_returns_data(self):
        fetcher = NowcastFetcher()
        result = fetcher.get_gdpnow()
        assert result is not None
        assert result.estimate != 0.0

    @pytest.mark.xfail(reason="Cleveland Fed inflnow API removed ~2025", strict=False)
    def test_cpinow_returns_data(self):
        fetcher = NowcastFetcher()
        result = fetcher.get_cpinow()
        assert result is not None
        assert result.estimate != 0.0

    def test_gdpnow_graceful_none(self):
        """GDPNow returns None (not raise) when endpoint is unavailable."""
        fetcher = NowcastFetcher()
        result = fetcher.get_gdpnow()
        # Currently expected to be None; will flip when URL is fixed
        assert result is None

    def test_cpinow_graceful_none(self):
        """CPI Nowcast returns None (not raise) when endpoint is unavailable."""
        fetcher = NowcastFetcher()
        result = fetcher.get_cpinow()
        assert result is None


class TestFedWatchFetcherLive:
    """Test FedWatchFetcher against CME API."""

    @pytest.mark.xfail(reason="CME blocks non-browser requests", strict=False)
    def test_fedwatch_returns_data(self):
        fetcher = FedWatchFetcher()
        result = fetcher.get_fedwatch()
        assert result is not None
        assert len(result.meetings) > 0

    def test_fedwatch_graceful_none(self):
        """FedWatch returns None (not raise) when CME blocks the request."""
        fetcher = FedWatchFetcher()
        result = fetcher.get_fedwatch()
        assert result is None


class TestConsensusFetcherLive:
    """Test ConsensusFetcher against FMP API."""

    @pytest.mark.xfail(reason="FMP legacy endpoint, requires old subscription", strict=False)
    def test_consensus_returns_data(self):
        fetcher = ConsensusFetcher()
        result = fetcher.get_consensus("CPI")
        assert result is not None
        assert result.estimate != 0.0

    def test_consensus_graceful_none(self):
        """Consensus returns None when API key is missing or endpoint fails."""
        fetcher = ConsensusFetcher()
        result = fetcher.get_consensus("CPI")
        assert result is None


class TestFedStatementFetcherLive:
    """Test FedStatementFetcher against federalreserve.gov.

    This is the ONE fetcher that currently works — Fed press releases
    are publicly accessible HTML pages.
    """

    def test_fetch_latest_statement(self):
        fetcher = FedStatementFetcher(local_dir="/tmp/sibyl_test_fomc")
        result = fetcher.get_latest_statement()
        assert result is not None
        assert result.doc_type == "statement"
        assert len(result.text) > 100
        assert result.meeting_date != ""

    def test_fetch_latest_minutes(self):
        fetcher = FedStatementFetcher(local_dir="/tmp/sibyl_test_fomc")
        result = fetcher.get_latest_minutes()
        assert result is not None
        assert result.doc_type == "minutes"
        assert len(result.text) > 100

    def test_source_is_fetched_or_local(self):
        fetcher = FedStatementFetcher(local_dir="/tmp/sibyl_test_fomc")
        result = fetcher.get_latest_statement()
        assert result is not None
        assert result.source in ("fetched", "local")

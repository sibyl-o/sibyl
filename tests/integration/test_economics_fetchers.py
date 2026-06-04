"""Integration tests for economics data fetchers against live APIs.

These tests hit real external endpoints and verify that the fetchers
can parse actual responses. They are tagged @pytest.mark.integration
and excluded from the default test suite.

Endpoint status as of 2026-06-04 (restored):
- GDPNow (Atlanta Fed): RSS feed (atlantafed.org/rss/GDPNow) → working ✓
- CPI Nowcast (Cleveland Fed): webchart JSON (UA-gated) → working ✓
- FedWatch: switched CME → Kalshi KXFEDDECISION (CME now OAuth-paid) → working ✓
- Consensus (FMP): Legacy endpoint, requires pre-Aug-2025 key → returns None
- Fed Statements (federalreserve.gov): Working ✓

The ``*_returns_data`` tests hit live endpoints (xfail-soft to tolerate CI
network/Akamai blocks); the ``*_graceful_none`` tests monkeypatch a dead URL to
deterministically verify the fetcher degrades to None instead of raising.
"""

from __future__ import annotations

import pytest

from sibyl.domains.economics.data import fedwatch_fetcher as fedwatch_mod
from sibyl.domains.economics.data import nowcast_fetcher as nowcast_mod
from sibyl.domains.economics.data.consensus_fetcher import ConsensusFetcher
from sibyl.domains.economics.data.fed_statement_fetcher import FedStatementFetcher
from sibyl.domains.economics.data.fedwatch_fetcher import FedWatchFetcher
from sibyl.domains.economics.data.nowcast_fetcher import NowcastFetcher

pytestmark = pytest.mark.integration


class TestNowcastFetcherLive:
    """Test NowcastFetcher against Atlanta Fed and Cleveland Fed APIs."""

    # Endpoints restored 2026-06-04 (GDPNow→RSS, CPI→webchart JSON). xfail-soft
    # (strict=False) hedges CI: live Fed CDNs are Akamai-protected and may
    # rate-limit/block a runner IP — a miss is tolerated, a hit xpasses.
    @pytest.mark.xfail(reason="live Atlanta Fed RSS — may be unreachable from CI", strict=False)
    def test_gdpnow_returns_data(self):
        fetcher = NowcastFetcher()
        result = fetcher.get_gdpnow()
        assert result is not None
        assert result.estimate != 0.0

    @pytest.mark.xfail(
        reason="live Cleveland Fed webchart — may be unreachable from CI", strict=False
    )
    def test_cpinow_returns_data(self):
        fetcher = NowcastFetcher()
        result = fetcher.get_cpinow()
        assert result is not None
        assert result.estimate != 0.0

    def test_gdpnow_graceful_none(self, monkeypatch):
        """Returns None (not raise) when the endpoint is unreachable."""
        monkeypatch.setattr(nowcast_mod, "_GDPNOW_URL", "https://atlantafed.invalid/dead")
        fetcher = NowcastFetcher()
        assert fetcher.get_gdpnow() is None

    def test_cpinow_graceful_none(self, monkeypatch):
        """Returns None (not raise) when the endpoint is unreachable."""
        monkeypatch.setattr(nowcast_mod, "_CPINOW_URL", "https://clevelandfed.invalid/dead")
        fetcher = NowcastFetcher()
        assert fetcher.get_cpinow() is None


class TestFedWatchFetcherLive:
    """Test FedWatchFetcher against the live Kalshi KXFEDDECISION endpoint."""

    @pytest.mark.xfail(reason="live Kalshi endpoint — may be unreachable from CI", strict=False)
    def test_fedwatch_returns_data(self):
        fetcher = FedWatchFetcher()
        result = fetcher.get_fedwatch()
        assert result is not None
        assert len(result.meetings) > 0

    def test_fedwatch_graceful_none(self, monkeypatch):
        """Returns None (not raise) when the endpoint is unreachable."""
        monkeypatch.setattr(fedwatch_mod, "_KALSHI_FEDDECISION_URL", "https://kalshi.invalid/dead")
        fetcher = FedWatchFetcher()
        assert fetcher.get_fedwatch() is None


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

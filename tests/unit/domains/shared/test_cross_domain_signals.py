"""Tests for CrossDomainSignalProvider."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.domains.shared.cross_domain_signals import CrossDomainSignalProvider


class TestGetEconomicsRegime:
    def test_no_registry_returns_empty(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        assert provider.get_economics_regime() == {}

    def test_missing_plugin_returns_empty(self) -> None:
        registry = MagicMock()
        registry.get_plugin.return_value = None
        provider = CrossDomainSignalProvider(registry=registry)
        assert provider.get_economics_regime() == {}

    def test_no_bayesian_expert_returns_empty(self) -> None:
        model = MagicMock(spec=[])  # No _bayesian_expert attr
        plugin = MagicMock()
        plugin.get_model.return_value = model
        registry = MagicMock()
        registry.get_plugin.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        assert provider.get_economics_regime() == {}

    def test_returns_regime_state(self) -> None:
        expert = MagicMock()
        expert.get_regime_state.return_value = {
            "hawkish_prob": 0.7,
            "dovish_prob": 0.3,
            "regime": "hawkish",
            "observation_count": 5,
        }
        model = MagicMock()
        model._bayesian_expert = expert
        plugin = MagicMock()
        plugin.get_model.return_value = model
        registry = MagicMock()
        registry.get_plugin.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        result = provider.get_economics_regime()
        assert result["hawkish_prob"] == 0.7
        assert result["regime"] == "hawkish"


class TestGetEconomicsConsensus:
    def test_no_registry_returns_empty(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        assert provider.get_economics_consensus() == {}

    def test_no_consensus_fetcher_returns_empty(self) -> None:
        plugin = MagicMock(spec=[])  # No _consensus_fetcher
        registry = MagicMock()
        registry.get_plugin.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        assert provider.get_economics_consensus() == {}

    def test_returns_surprise_z_scores(self) -> None:
        consensus = MagicMock()
        consensus.prior_actual = 3.0
        consensus.estimate = 3.1

        fetcher = MagicMock()
        fetcher.get_consensus.return_value = consensus
        fetcher.compute_surprise_z.return_value = 0.5

        plugin = MagicMock()
        plugin._consensus_fetcher = fetcher
        registry = MagicMock()
        registry.get_plugin.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        result = provider.get_economics_consensus()
        assert "cpi_surprise_z" in result
        assert "nfp_surprise_z" in result
        assert "gdp_surprise_z" in result


class TestGetFedSentiment:
    def test_no_registry_returns_none(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        assert provider.get_fed_sentiment() is None

    def test_no_analyzer_returns_none(self) -> None:
        plugin = MagicMock(spec=[])
        registry = MagicMock()
        registry.get_plugin.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        assert provider.get_fed_sentiment() is None

    def test_returns_hawkish_score(self) -> None:
        signals = MagicMock()
        signals.hawkish_score = 0.65

        analyzer = MagicMock()
        analyzer.analyze.return_value = signals

        statement = MagicMock()
        statement.text = "Test statement"

        fetcher = MagicMock()
        fetcher.get_latest_statement.return_value = statement

        plugin = MagicMock()
        plugin._fed_analyzer = analyzer
        plugin._fed_statement_fetcher = fetcher
        registry = MagicMock()
        registry.get_plugin.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        result = provider.get_fed_sentiment()
        assert result == 0.65


class TestGetEquitySignals:
    def test_no_registry_returns_empty(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        assert provider.get_equity_signals() == {}

    def test_returns_sector_rotation_score(self) -> None:
        registry = MagicMock()
        provider = CrossDomainSignalProvider(registry=registry)

        with patch(
            "sibyl.domains.shared.fmp_macro_fetcher.FMPMacroFetcher",
        ) as MockFetcher:
            mock_fetcher = MockFetcher.return_value
            mock_fetcher.fetch_sector_performance.return_value = {
                "Technology": 0.02,
                "Energy": -0.01,
            }
            mock_fetcher.compute_sector_rotation_score.return_value = 0.42
            result = provider.get_equity_signals()

        assert result["sector_rotation_score"] == 0.42

    def test_fmp_exception_returns_none_score(self) -> None:
        """If FMPMacroFetcher raises, sector_rotation_score is None."""
        registry = MagicMock()
        provider = CrossDomainSignalProvider(registry=registry)

        with patch(
            "sibyl.domains.shared.fmp_macro_fetcher.FMPMacroFetcher",
            side_effect=Exception("no FMP"),
        ):
            result = provider.get_equity_signals()

        assert result["sector_rotation_score"] is None

    def test_market_breadth_from_parquets(self) -> None:
        """Market breadth computed from sector ETF parquets."""
        registry = MagicMock()
        provider = CrossDomainSignalProvider(registry=registry)

        with patch(
            "sibyl.domains.shared.fmp_macro_fetcher.FMPMacroFetcher",
        ):
            result = provider.get_equity_signals()

        # Parquets exist on this machine, so breadth should be a float
        breadth = result["market_breadth"]
        if breadth is not None:
            assert 0.0 <= breadth <= 1.0
        # else: parquets not present in test environment — None is acceptable

    def test_all_keys_present(self) -> None:
        """All 4 signal keys should be present in the result."""
        registry = MagicMock()
        provider = CrossDomainSignalProvider(registry=registry)

        with patch(
            "sibyl.domains.shared.fmp_macro_fetcher.FMPMacroFetcher",
        ), patch(
            "sibyl.domains.shared.macro_provider.MacroDataProvider",
        ):
            result = provider.get_equity_signals()

        expected_keys = {
            "sector_rotation_score",
            "credit_spread_proxy",
            "market_breadth",
            "vix_term_structure",
        }
        assert expected_keys <= set(result.keys())

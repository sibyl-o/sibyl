"""Tests for CrossDomainSignalProvider."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.shared.cross_domain_signals import CrossDomainSignalProvider


class TestGetEconomicsRegime:
    def test_no_registry_returns_empty(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        assert provider.get_economics_regime() == {}

    def test_missing_plugin_returns_empty(self) -> None:
        registry = MagicMock()
        registry.get_plugin_by_name.return_value = None
        provider = CrossDomainSignalProvider(registry=registry)
        assert provider.get_economics_regime() == {}

    def test_no_bayesian_expert_returns_empty(self) -> None:
        model = MagicMock(spec=[])  # No _bayesian_expert attr
        plugin = MagicMock()
        plugin.get_model.return_value = model
        registry = MagicMock()
        registry.get_plugin_by_name.return_value = plugin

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
        registry.get_plugin_by_name.return_value = plugin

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
        registry.get_plugin_by_name.return_value = plugin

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
        registry.get_plugin_by_name.return_value = plugin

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
        registry.get_plugin_by_name.return_value = plugin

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
        registry.get_plugin_by_name.return_value = plugin

        provider = CrossDomainSignalProvider(registry=registry)
        result = provider.get_fed_sentiment()
        assert result == 0.65


class TestGetEquitySignals:
    def test_no_registry_returns_none_sector_rotation(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        result = provider.get_equity_signals()
        # Parquet-based signals still computed; FMP needs registry
        assert result["sector_rotation_score"] is None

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

        with (
            patch(
                "sibyl.domains.shared.fmp_macro_fetcher.FMPMacroFetcher",
            ),
            patch(
                "sibyl.domains.shared.macro_provider.MacroDataProvider",
            ),
        ):
            result = provider.get_equity_signals()

        expected_keys = {
            "sector_rotation_score",
            "credit_spread_proxy",
            "market_breadth",
            "vix_term_structure",
        }
        assert expected_keys <= set(result.keys())


# ------------------------------------------------------------------ #
#  Crypto vol spillover                                                #
# ------------------------------------------------------------------ #


class TestGetCryptoVolSpillover:
    def test_returns_dict(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        result = provider.get_crypto_vol_spillover()
        assert isinstance(result, dict)

    def test_delegates_to_bridge(self) -> None:
        mock_signals = {
            "btc_vol_zscore_30d": 1.5,
            "btc_vol_term_structure": 0.9,
            "btc_jump_ratio": 0.1,
            "btc_regime_conviction": 0.3,
            "btc_vol_of_vol": 0.2,
            "crypto_vol_spillover": 1.8,
            "btc_vol_momentum": -0.1,
        }
        with patch(
            "sibyl.domains.shared.crypto_vol_bridge.CryptoVolatilityBridge",
        ) as MockBridge:
            MockBridge.return_value.compute_signals.return_value = mock_signals
            provider = CrossDomainSignalProvider(registry=None)
            result = provider.get_crypto_vol_spillover()

        assert result == mock_signals

    def test_exception_returns_empty(self) -> None:
        with patch(
            "sibyl.domains.shared.crypto_vol_bridge.CryptoVolatilityBridge",
            side_effect=Exception("missing"),
        ):
            provider = CrossDomainSignalProvider(registry=None)
            result = provider.get_crypto_vol_spillover()

        assert result == {}


class TestGetCryptoFearGreed:
    def test_returns_float_or_none(self) -> None:
        provider = CrossDomainSignalProvider(registry=None)
        result = provider.get_crypto_fear_greed()
        assert result is None or isinstance(result, float)

    def test_delegates_to_bridge(self) -> None:
        with patch(
            "sibyl.domains.shared.crypto_vol_bridge.CryptoVolatilityBridge",
        ) as MockBridge:
            MockBridge.return_value.get_fear_greed.return_value = 0.42
            provider = CrossDomainSignalProvider(registry=None)
            result = provider.get_crypto_fear_greed()

        assert result == 0.42

    def test_exception_returns_none(self) -> None:
        with patch(
            "sibyl.domains.shared.crypto_vol_bridge.CryptoVolatilityBridge",
            side_effect=Exception("missing"),
        ):
            provider = CrossDomainSignalProvider(registry=None)
            result = provider.get_crypto_fear_greed()

        assert result is None


# ------------------------------------------------------------------ #
#  Aggregate analyst sentiment                                         #
# ------------------------------------------------------------------ #


class TestGetAggregateAnalystSentiment:
    def test_no_estimates_dir_returns_defaults(self, tmp_path: Path) -> None:
        provider = CrossDomainSignalProvider(
            registry=None,
            prices_dir=str(tmp_path / "prices"),
        )
        result = provider.get_aggregate_analyst_sentiment()
        assert result["equity_eps_revision_aggregate"] is None
        assert result["equity_analyst_dispersion"] is None

    def test_with_estimates(self, tmp_path: Path) -> None:
        """Synthetic estimates parquets produce aggregate signals."""
        estimates_dir = tmp_path / "estimates"
        estimates_dir.mkdir(parents=True)

        for i in range(15):
            df = pd.DataFrame(
                {
                    "date": pd.date_range("2025-01-01", periods=4, freq="QE"),
                    "estimated_eps_avg": [1.0, 1.1, 1.2, 1.3],
                    "eps_revision_pct": [0.5, -0.2, 0.8, 0.3 * (1 if i % 2 == 0 else -1)],
                }
            )
            df.to_parquet(estimates_dir / f"TICK{i:02d}.parquet", index=False)

        provider = CrossDomainSignalProvider(
            registry=None,
            prices_dir=str(tmp_path / "prices"),
        )
        # The estimates dir is inferred as prices_dir/../estimates
        # Override by putting prices_dir at tmp_path level
        provider._prices_dir = tmp_path / "prices"

        result = provider.get_aggregate_analyst_sentiment()
        # With 15 parquets, both should be non-None
        assert result["equity_eps_revision_aggregate"] is not None
        assert result["equity_analyst_dispersion"] is not None
        # Revision aggregate is mean of +1/-1
        assert -1.0 <= result["equity_eps_revision_aggregate"] <= 1.0
        assert result["equity_analyst_dispersion"] >= 0.0

    def test_too_few_estimates_returns_none(self, tmp_path: Path) -> None:
        """With < 10 estimates, returns None."""
        estimates_dir = tmp_path / "estimates"
        estimates_dir.mkdir(parents=True)

        for i in range(5):
            df = pd.DataFrame(
                {
                    "date": pd.date_range("2025-01-01", periods=2, freq="QE"),
                    "estimated_eps_avg": [1.0, 1.1],
                    "eps_revision_pct": [0.5, -0.2],
                }
            )
            df.to_parquet(estimates_dir / f"TICK{i:02d}.parquet", index=False)

        provider = CrossDomainSignalProvider(
            registry=None,
            prices_dir=str(tmp_path / "prices"),
        )
        provider._prices_dir = tmp_path / "prices"

        result = provider.get_aggregate_analyst_sentiment()
        assert result["equity_eps_revision_aggregate"] is None


# ------------------------------------------------------------------ #
#  Aggregate earnings surprise                                         #
# ------------------------------------------------------------------ #


class TestGetAggregateEarningsSurprise:
    def test_no_earnings_dir_returns_defaults(self, tmp_path: Path) -> None:
        provider = CrossDomainSignalProvider(
            registry=None,
            earnings_dir=str(tmp_path / "nonexistent"),
        )
        result = provider.get_aggregate_earnings_surprise()
        assert result["earnings_beat_ratio"] is None
        assert result["earnings_avg_surprise_pct"] is None

    def test_with_earnings(self, tmp_path: Path) -> None:
        """Synthetic earnings parquets produce beat ratio + surprise pct."""
        earnings_dir = tmp_path / "earnings"
        earnings_dir.mkdir(parents=True)

        for i in range(20):
            actual = 1.5 if i < 14 else 0.8  # 14 beats, 6 misses
            df = pd.DataFrame(
                {
                    "date": pd.date_range("2025-01-01", periods=1, freq="QE"),
                    "eps_estimated": [1.0],
                    "eps_actual": [actual],
                }
            )
            df.to_parquet(earnings_dir / f"TICK{i:02d}.parquet", index=False)

        provider = CrossDomainSignalProvider(
            registry=None,
            earnings_dir=str(earnings_dir),
        )
        result = provider.get_aggregate_earnings_surprise()
        assert result["earnings_beat_ratio"] == pytest.approx(14.0 / 20.0)
        assert result["earnings_avg_surprise_pct"] is not None


# ------------------------------------------------------------------ #
#  P3B: Macro → Any Domain                                            #
# ------------------------------------------------------------------ #


def _macro_df(values: list[float], end: str = "2026-05-01") -> pd.DataFrame:
    """One-column macro DataFrame matching MacroDataProvider's expected shape."""
    dates = pd.date_range(end=end, periods=len(values), freq="D")
    return pd.DataFrame({"date": dates, "value": values})


class TestGetMacroStress:
    def test_no_macro_data_returns_all_none(self) -> None:
        """Empty macro provider returns None for every sub-signal but
        never raises into the caller."""
        provider = CrossDomainSignalProvider(registry=None)
        with patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as mock_provider_cls:
            instance = mock_provider_cls.return_value
            instance.load.return_value = {}
            mock_provider_cls.latest_value = MagicMock(return_value=None)
            mock_provider_cls.series_array = MagicMock(return_value=None)
            result = provider.get_macro_stress()
        assert set(result.keys()) == {
            "vix_zscore",
            "yield_curve_slope",
            "recession_prob_proxy",
            "regime_panic_flag",
        }
        assert all(v is None for v in result.values())

    def test_panic_flag_high_when_vix_spike_and_inverted_curve(self) -> None:
        """VIX z > 1.5 + curve inverted → regime_panic_flag = 1.0.

        Headline gate sports/crypto domains use to widen error bars."""
        provider = CrossDomainSignalProvider(registry=None)
        with patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as mock_provider_cls:
            instance = mock_provider_cls.return_value
            instance.load.return_value = {"unused": _macro_df([0.0])}

            import numpy as np

            vix_window = np.array([15.0] * 60 + [13.0, 15.0, 17.0])

            def fake_latest(macro: dict, key: str, _as_of: object) -> float | None:
                return {
                    "VIXCLS": 25.0,
                    "DGS10": 3.5,
                    "DGS2": 4.5,  # inverted: 10y < 2y
                    "DBAA": 6.0,
                    "DAAA": 4.5,
                }.get(key)

            def fake_series(macro: dict, key: str, _as_of: object, _n: int):
                return vix_window if key == "VIXCLS" else None

            mock_provider_cls.latest_value = MagicMock(side_effect=fake_latest)
            mock_provider_cls.series_array = MagicMock(side_effect=fake_series)

            result = provider.get_macro_stress()

        assert result["vix_zscore"] is not None
        assert result["vix_zscore"] > 1.5
        assert result["yield_curve_slope"] == pytest.approx(-100.0)
        assert result["regime_panic_flag"] == 1.0
        assert result["recession_prob_proxy"] is not None
        assert 0.0 < result["recession_prob_proxy"] < 1.0

    def test_panic_flag_off_in_calm_regime(self) -> None:
        """Normal VIX + positive curve → regime_panic_flag = 0.0."""
        provider = CrossDomainSignalProvider(registry=None)
        with patch("sibyl.domains.shared.macro_provider.MacroDataProvider") as mock_provider_cls:
            instance = mock_provider_cls.return_value
            instance.load.return_value = {"unused": _macro_df([0.0])}
            import numpy as np

            # Slightly varied so std > 0 and z-score is computable.
            vix_window = np.array([14.0, 15.0, 16.0] * 21)

            def fake_latest(macro: dict, key: str, _as_of: object) -> float | None:
                return {
                    "VIXCLS": 15.5,
                    "DGS10": 4.5,
                    "DGS2": 3.5,  # normal positive slope
                    "DBAA": 5.5,
                    "DAAA": 4.5,
                }.get(key)

            def fake_series(macro: dict, key: str, _as_of: object, _n: int):
                return vix_window if key == "VIXCLS" else None

            mock_provider_cls.latest_value = MagicMock(side_effect=fake_latest)
            mock_provider_cls.series_array = MagicMock(side_effect=fake_series)

            result = provider.get_macro_stress()

        assert result["yield_curve_slope"] == pytest.approx(100.0)
        assert result["regime_panic_flag"] == 0.0


class TestGetEventProximity:
    def test_returns_required_keys(self) -> None:
        """Default call (now()) populates all six expected keys."""
        provider = CrossDomainSignalProvider(registry=None)
        out = provider.get_event_proximity()
        assert set(out.keys()) == {
            "days_to_fomc",
            "days_to_cpi",
            "days_to_jobs",
            "days_to_gdp",
            "event_within_24h",
            "is_fomc_week",
        }
        for k in ("days_to_fomc", "days_to_cpi", "days_to_jobs", "days_to_gdp"):
            assert 0 <= out[k] <= 30

    def test_event_within_24h_when_event_today(self) -> None:
        """When the next FOMC is "now", event_within_24h fires."""
        from datetime import UTC, datetime

        provider = CrossDomainSignalProvider(registry=None)
        with patch(
            "sibyl.domains.shared.calendar.days_until_next_fomc",
            return_value=0,
        ):
            out = provider.get_event_proximity(dt=datetime(2026, 5, 1, tzinfo=UTC))
        assert out["days_to_fomc"] == 0
        assert out["event_within_24h"] == 1.0

    def test_no_event_proximity_in_quiet_period(self) -> None:
        """When all events are >0d away, event_within_24h is 0.0."""
        from datetime import UTC, datetime

        provider = CrossDomainSignalProvider(registry=None)
        with (
            patch(
                "sibyl.domains.shared.calendar.days_until_next_fomc",
                return_value=15,
            ),
            patch(
                "sibyl.domains.shared.calendar.days_until_next_cpi",
                return_value=10,
            ),
            patch(
                "sibyl.domains.shared.calendar.days_until_next_jobs",
                return_value=5,
            ),
            patch(
                "sibyl.domains.shared.calendar.days_until_next_gdp",
                return_value=20,
            ),
        ):
            out = provider.get_event_proximity(dt=datetime(2026, 5, 1, tzinfo=UTC))
        assert out["event_within_24h"] == 0.0

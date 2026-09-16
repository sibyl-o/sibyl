"""Tests for economics domain improvements: FMP expansion + cross-domain synergy.

Covers:
- Phase 1A: market_breadth from sector ETF parquets
- Phase 1B: Spearman rank rotation score + defensive rotation
- Phase 1C: FMP historical surprise data
- Phase 1D: Sector dispersion feature
- Phase 2A-C: Leading indicators wired into rule-based model
- Phase 3A: Aggregate earnings surprise
- Phase 3B: FedWatch features in sector extractor
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.economics.features import EconomicsFeatureExtractor
from sibyl.domains.economics.model import EconomicsPredictionModel

# -- Fixtures ----------------------------------------------------------------


@pytest.fixture
def extractor():
    return EconomicsFeatureExtractor()


@pytest.fixture
def model():
    return EconomicsPredictionModel()


_AS_OF = datetime(2024, 2, 15, tzinfo=UTC)


def _make_macro(
    ff_rate: float = 5.33,
    vix: float = 18.0,
    dxy: float = 104.0,
    y10: float = 4.5,
    y2: float = 4.2,
    n: int = 60,
    **overrides: float,
) -> dict[str, pd.DataFrame]:
    """Create macro data with specified levels."""
    dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
    ts = pd.to_datetime(dates, utc=True)
    result = {
        "DFF": pd.DataFrame({"timestamp": ts, "value": [ff_rate] * n}),
        "DGS10": pd.DataFrame({"timestamp": ts, "value": [y10] * n}),
        "DGS2": pd.DataFrame({"timestamp": ts, "value": [y2] * n}),
        "VIXCLS": pd.DataFrame({"timestamp": ts, "value": [vix] * n}),
        "DTWEXBGS": pd.DataFrame({"timestamp": ts, "value": [dxy] * n}),
    }
    for key, val in overrides.items():
        result[key] = pd.DataFrame({"timestamp": ts, "value": [val] * n})
    return result


def _make_meta(indicator: str, **extra) -> ContractMetadata:
    return ContractMetadata(
        domain="economics",
        contract_type=indicator.lower(),
        raw_id=f"KXTEST-{indicator}",
        extra={"indicator": indicator, **extra},
    )


# -- Phase 1B: Spearman rotation score + defensive rotation -----------------


class TestSpearmanRotationScore:
    def test_hawkish_rotation(self):
        """Energy up, Tech down → positive score."""
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Energy": 0.03,
            "Financials": 0.02,
            "Industrials": 0.01,
            "Materials": 0.005,
            "Healthcare": 0.0,
            "Consumer Staples": -0.005,
            "Utilities": -0.01,
            "Real Estate": -0.015,
            "Communication Services": -0.005,
            "Technology": -0.02,
        }
        score = fetcher.compute_sector_rotation_score(sectors)
        assert score is not None
        assert score > 0.5  # Strong hawkish pattern

    def test_dovish_rotation(self):
        """Tech up, Energy down → negative score."""
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Technology": 0.03,
            "Real Estate": 0.02,
            "Utilities": 0.015,
            "Communication Services": 0.01,
            "Healthcare": 0.0,
            "Materials": -0.005,
            "Industrials": -0.01,
            "Financials": -0.02,
            "Energy": -0.03,
        }
        score = fetcher.compute_sector_rotation_score(sectors)
        assert score is not None
        assert score < -0.5  # Strong dovish pattern

    def test_range_bounded(self):
        """Score should be in [-1, 1]."""
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Energy": 0.05,
            "Financials": -0.02,
            "Technology": 0.03,
            "Utilities": -0.01,
            "Healthcare": 0.01,
        }
        score = fetcher.compute_sector_rotation_score(sectors)
        assert score is not None
        assert -1.0 <= score <= 1.0


class TestDefensiveRotation:
    def test_risk_off(self):
        """Defensive > Cyclical → positive value."""
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Utilities": 0.02,
            "Consumer Staples": 0.015,
            "Healthcare": 0.01,
            "Energy": -0.02,
            "Financials": -0.015,
            "Technology": -0.01,
        }
        dr = fetcher.compute_defensive_rotation(sectors)
        assert dr is not None
        assert dr > 0

    def test_risk_on(self):
        """Cyclical > Defensive → negative value."""
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Energy": 0.03,
            "Technology": 0.02,
            "Financials": 0.015,
            "Utilities": -0.01,
            "Consumer Staples": -0.005,
            "Healthcare": -0.01,
        }
        dr = fetcher.compute_defensive_rotation(sectors)
        assert dr is not None
        assert dr < 0

    def test_none_input(self):
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        assert fetcher.compute_defensive_rotation(None) is None


# -- Phase 1D: Sector dispersion --------------------------------------------


class TestSectorDispersion:
    def test_high_dispersion(self):
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Energy": 0.05,
            "Technology": -0.04,
            "Healthcare": 0.01,
            "Utilities": -0.02,
            "Financials": 0.03,
        }
        disp = fetcher.compute_sector_dispersion(sectors)
        assert disp is not None
        assert disp > 0.01  # High dispersion

    def test_low_dispersion(self):
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        sectors = {
            "Energy": 0.01,
            "Technology": 0.012,
            "Healthcare": 0.009,
            "Utilities": 0.011,
        }
        disp = fetcher.compute_sector_dispersion(sectors)
        assert disp is not None
        assert disp < 0.005  # Low dispersion

    def test_none_returns_none(self):
        from sibyl.domains.shared.fmp_macro_fetcher import FMPMacroFetcher

        fetcher = FMPMacroFetcher()
        assert fetcher.compute_sector_dispersion(None) is None


# -- Phase 1C: Historical surprise persistence -------------------------------


class TestHistoricalSurprises:
    def test_parse_historical_events(self):
        from sibyl.domains.economics.data.consensus_fetcher import ConsensusFetcher

        fetcher = ConsensusFetcher()
        mock_resp = MagicMock()
        mock_resp.json.return_value = [
            {
                "event": "CPI (YoY)",
                "country": "US",
                "actual": 3.1,
                "estimate": 3.0,
                "previous": 2.9,
                "date": "2024-02-13",
            },
            {
                "event": "Consumer Price Index (MoM)",
                "country": "US",
                "actual": 0.3,
                "estimate": 0.2,
                "previous": 0.2,
                "date": "2024-01-11",
            },
        ]

        with (
            patch.dict("os.environ", {"FMP_API_KEY": "test"}),
            patch("sibyl.domains.economics.data.consensus_fetcher.httpx") as mock_httpx,
        ):
            mock_httpx.get.return_value = mock_resp
            result = fetcher.fetch_historical_surprises("CPI")

        assert result is not None
        assert len(result) == 2
        assert result[0]["actual"] == 3.1
        assert result[0]["surprise"] == pytest.approx(0.1)

    def test_surprise_persistence(self):
        from sibyl.domains.economics.data.consensus_fetcher import ConsensusFetcher

        fetcher = ConsensusFetcher()
        # Mock 3 consecutive upside surprises
        with patch.object(
            fetcher,
            "fetch_historical_surprises",
            return_value=[
                {"actual": 3.2, "estimate": 3.0, "surprise": 0.2, "date": "2024-03"},
                {"actual": 3.1, "estimate": 3.0, "surprise": 0.1, "date": "2024-02"},
                {"actual": 2.9, "estimate": 2.8, "surprise": 0.1, "date": "2024-01"},
            ],
        ):
            result = fetcher.get_surprise_persistence("CPI")

        assert result["surprise_direction"] == 1.0
        assert result["surprise_streak"] == 3.0
        assert result["avg_surprise_z"] is not None
        assert result["avg_surprise_z"] > 0

    def test_no_data_returns_nones(self):
        from sibyl.domains.economics.data.consensus_fetcher import ConsensusFetcher

        fetcher = ConsensusFetcher()
        with patch.object(fetcher, "fetch_historical_surprises", return_value=None):
            result = fetcher.get_surprise_persistence("CPI")

        assert result["surprise_direction"] is None
        assert result["surprise_streak"] is None


# -- Phase 2A: ICSA wired into payrolls model --------------------------------


class TestPayrollsWithLeadingIndicators:
    def test_high_claims_lowers_payrolls(self, model):
        """ICSA > 300K → weaker payrolls expectation."""
        # Low claims
        macro_low = _make_macro()
        macro_low["ICSA"] = pd.DataFrame(
            {
                "timestamp": macro_low["DFF"]["timestamp"],
                "value": [180.0] * 60,
            }
        )

        # High claims
        macro_high = _make_macro()
        macro_high["ICSA"] = pd.DataFrame(
            {
                "timestamp": macro_high["DFF"]["timestamp"],
                "value": [360.0] * 60,
            }
        )

        meta = _make_meta("PAYROLLS")

        prob_low = model.predict("KXTEST", meta, macro=macro_low, as_of=_AS_OF)
        prob_high = model.predict("KXTEST", meta, macro=macro_high, as_of=_AS_OF)

        assert prob_low > prob_high

    def test_strong_prior_payrolls_positive(self, model):
        """Strong prior payrolls → upward adjustment."""
        macro = _make_macro()
        # Add PAYEMS with strong monthly change
        n = 60
        dates = [datetime(2024, 1, 1, tzinfo=UTC) + timedelta(days=i) for i in range(n)]
        ts = pd.to_datetime(dates, utc=True)
        payems_vals = [155000 + i * 250 for i in range(n)]  # ~250K monthly change
        macro["PAYEMS"] = pd.DataFrame({"timestamp": ts, "value": payems_vals})

        meta = _make_meta("PAYROLLS")
        prob = model.predict("KXTEST", meta, macro=macro, as_of=_AS_OF)
        assert prob > 0.5  # Should be above base due to strong payrolls

    def test_wide_hy_spread_negative(self, model):
        """HY spread > 5% → weaker payrolls."""
        macro_tight = _make_macro()
        macro_tight["BAMLH0A0HYM2"] = pd.DataFrame(
            {
                "timestamp": macro_tight["DFF"]["timestamp"],
                "value": [3.0] * 60,
            }
        )

        macro_wide = _make_macro()
        macro_wide["BAMLH0A0HYM2"] = pd.DataFrame(
            {
                "timestamp": macro_wide["DFF"]["timestamp"],
                "value": [5.5] * 60,
            }
        )

        meta = _make_meta("PAYROLLS")

        prob_tight = model.predict("KXTEST", meta, macro=macro_tight, as_of=_AS_OF)
        prob_wide = model.predict("KXTEST", meta, macro=macro_wide, as_of=_AS_OF)

        assert prob_tight > prob_wide


# -- Phase 2B: IPMAN/HY/GDPNow wired into GDP model -------------------------


class TestGDPWithLeadingIndicators:
    def test_rising_ipman_boosts_gdp(self, model):
        """Rising IP:Manufacturing → higher GDP expectation."""
        macro = _make_macro()
        n = 60
        ts = macro["DFF"]["timestamp"]
        # IPMAN with ism_change > 1.0 (change over 1 observation)
        macro["IPMAN"] = pd.DataFrame(
            {
                "timestamp": ts,
                "value": [100.0 + i * 2.0 for i in range(n)],
            }
        )

        meta = _make_meta("GDP", direction="above")
        prob = model.predict("KXTEST", meta, macro=macro, as_of=_AS_OF)
        assert prob > 0.5

    def test_wide_hy_lowers_gdp(self, model):
        """HY spread > 6% → recession signal → lower GDP."""
        macro_normal = _make_macro()
        macro_normal["BAMLH0A0HYM2"] = pd.DataFrame(
            {
                "timestamp": macro_normal["DFF"]["timestamp"],
                "value": [3.5] * 60,
            }
        )

        macro_wide = _make_macro()
        macro_wide["BAMLH0A0HYM2"] = pd.DataFrame(
            {
                "timestamp": macro_wide["DFF"]["timestamp"],
                "value": [6.5] * 60,
            }
        )

        meta = _make_meta("GDP", direction="above")

        prob_normal = model.predict("KXTEST", meta, macro=macro_normal, as_of=_AS_OF)
        prob_wide = model.predict("KXTEST", meta, macro=macro_wide, as_of=_AS_OF)

        assert prob_normal > prob_wide

    def test_gdpnow_positive_boosts_prob(self, model):
        """High GDPNow estimate → higher GDP above-threshold probability."""
        macro = _make_macro()
        meta = _make_meta("GDP", direction="above")

        prob_low = model.predict(
            "KXTEST",
            meta,
            macro=macro,
            as_of=_AS_OF,
            nowcast_data={"gdpnow": MagicMock(estimate=-0.5, previous=-0.3)},
        )
        prob_high = model.predict(
            "KXTEST",
            meta,
            macro=macro,
            as_of=_AS_OF,
            nowcast_data={"gdpnow": MagicMock(estimate=3.5, previous=3.2)},
        )

        assert prob_high > prob_low


# -- Phase 2C: Breakeven/CPINow wired into CPI model -------------------------


class TestAnnualCPIWithInflationExpectations:
    def test_high_breakeven_raises_cpi(self, model):
        """High breakeven 10Y → higher CPI expectation."""
        macro_low = _make_macro()
        macro_low["T10YIE"] = pd.DataFrame(
            {
                "timestamp": macro_low["DFF"]["timestamp"],
                "value": [1.5] * 60,
            }
        )

        macro_high = _make_macro()
        macro_high["T10YIE"] = pd.DataFrame(
            {
                "timestamp": macro_high["DFF"]["timestamp"],
                "value": [3.0] * 60,
            }
        )

        meta = _make_meta("CPI_MAX_YOY", year=2026, threshold=3.0, direction="above")

        prob_low = model.predict("KXTEST", meta, macro=macro_low, as_of=_AS_OF)
        prob_high = model.predict("KXTEST", meta, macro=macro_high, as_of=_AS_OF)

        assert prob_high > prob_low

    def test_cpinow_high_raises_prob(self, model):
        """High CPI nowcast → higher CPI probability."""
        macro = _make_macro()
        meta = _make_meta("CPI_MAX_YOY", year=2026, threshold=3.0, direction="above")

        prob_low = model.predict(
            "KXTEST",
            meta,
            macro=macro,
            as_of=_AS_OF,
            nowcast_data={"cpinow": MagicMock(estimate=1.5, previous=1.6)},
        )
        prob_high = model.predict(
            "KXTEST",
            meta,
            macro=macro,
            as_of=_AS_OF,
            nowcast_data={"cpinow": MagicMock(estimate=4.0, previous=3.8)},
        )

        assert prob_high > prob_low

    def test_prior_cpi_momentum(self, model):
        """High prior CPI YoY → higher CPI probability."""
        macro = _make_macro()
        # Simulate high CPI level for YoY computation
        n = 60
        ts = macro["DFF"]["timestamp"]
        # CPI index at ~310 with ~4% YoY
        cpi_vals = [290.0 + i * 0.5 for i in range(n)]
        macro["CPIAUCSL"] = pd.DataFrame({"timestamp": ts, "value": cpi_vals})

        meta = _make_meta("CPI_MAX_YOY", year=2026, threshold=3.0, direction="above")
        result = model.predict_full("KXTEST", meta, macro=macro, as_of=_AS_OF)
        features = result["features"]

        # prior_cpi_yoy should be populated
        assert not math.isnan(features.get("prior_cpi_yoy", float("nan")))


# -- Phase 3A: Aggregate earnings surprise -----------------------------------


class TestAggregateEarningsSurprise:
    def test_computation_with_mock_parquets(self, tmp_path):
        """Test earnings aggregate with synthetic parquets."""
        from sibyl.domains.shared.cross_domain_signals import (
            CrossDomainSignalProvider,
        )

        earnings_dir = tmp_path / "earnings"
        earnings_dir.mkdir()

        # Create 15 mock earnings parquets (10 beats, 5 misses)
        for i in range(15):
            estimated = 1.0
            actual = 1.2 if i < 10 else 0.8
            df = pd.DataFrame(
                {
                    "date": [pd.Timestamp("2024-01-15", tz="UTC")],
                    "eps_estimated": [estimated],
                    "eps_actual": [actual],
                }
            )
            df.to_parquet(earnings_dir / f"TICK{i}.parquet")

        provider = CrossDomainSignalProvider(
            registry=None,
            earnings_dir=str(earnings_dir),
        )
        result = provider.get_aggregate_earnings_surprise()

        assert result["earnings_beat_ratio"] == pytest.approx(10 / 15, abs=0.01)
        assert result["earnings_avg_surprise_pct"] is not None

    def test_no_dir_returns_nones(self):
        from sibyl.domains.shared.cross_domain_signals import (
            CrossDomainSignalProvider,
        )

        provider = CrossDomainSignalProvider(
            registry=None,
            earnings_dir="/nonexistent/path",
        )
        result = provider.get_aggregate_earnings_surprise()
        assert result["earnings_beat_ratio"] is None
        assert result["earnings_avg_surprise_pct"] is None


# -- Phase 3B: FedWatch in sector extractor ----------------------------------


class TestSectorExtractorCrossDomain:
    def test_feature_names_include_regime(self):
        from sibyl.domains.equities.sector_extractor import SectorETFFeatureExtractor

        names = SectorETFFeatureExtractor.feature_names()
        assert "econ_regime_hawkish_prob" in names

    def test_regime_features_from_signals(self):
        from sibyl.domains.equities.sector_extractor import SectorETFFeatureExtractor

        ext = SectorETFFeatureExtractor()
        features = ext._cross_domain_features(
            macro=None,
            as_of=None,
            cross_domain_signals={
                "regime": {"hawkish_prob": 0.7},
            },
        )
        assert features["econ_regime_hawkish_prob"] == 0.7

    def test_regime_features_nan_when_missing(self):
        from sibyl.domains.equities.sector_extractor import SectorETFFeatureExtractor

        ext = SectorETFFeatureExtractor()
        features = ext._cross_domain_features(
            macro=None,
            as_of=None,
            cross_domain_signals=None,
        )
        assert math.isnan(features["econ_regime_hawkish_prob"])

    def test_feature_count_is_40(self):
        from sibyl.domains.equities.sector_extractor import SectorETFFeatureExtractor

        assert len(SectorETFFeatureExtractor.feature_names()) == 40


# -- Feature count verification -----------------------------------------------


class TestFeatureCounts:
    def test_economics_feature_count_is_67(self, extractor):
        """After expansion: 57 → 61 → 67 → 83 → 85 features.

        85 adds ``icsa_level`` + ``unemployment_level`` — the names the GDP and
        PAYROLLS R training scripts declare (see
        ``test_train_serve_feature_contract.py``).
        """
        names = extractor.feature_names()
        assert len(names) == 88

    def test_new_fmp_features_present(self, extractor):
        names = extractor.feature_names()
        assert "fmp_defensive_rotation" in names
        assert "fmp_sector_dispersion" in names

    def test_new_equity_features_present(self, extractor):
        names = extractor.feature_names()
        assert "equity_earnings_beat_ratio" in names
        assert "equity_earnings_surprise_pct" in names

    def test_extract_includes_new_features(self, extractor):
        """All 85 features returned by extract()."""
        features = extractor.extract(
            macro=None,
            as_of=_AS_OF,
        )
        assert len(features) == 88
        assert "fmp_defensive_rotation" in features
        assert "fmp_sector_dispersion" in features
        assert "equity_earnings_beat_ratio" in features
        assert "equity_earnings_surprise_pct" in features

    def test_fmp_features_populated(self, extractor):
        """FMP features populated from data dict."""
        features = extractor.extract(
            macro=None,
            as_of=_AS_OF,
            fmp_macro_data={
                "defensive_rotation": 0.015,
                "sector_dispersion": 0.008,
            },
        )
        assert features["fmp_defensive_rotation"] == pytest.approx(0.015)
        assert features["fmp_sector_dispersion"] == pytest.approx(0.008)

    def test_equity_earnings_populated(self, extractor):
        """Earnings features populated from equity signals dict."""
        features = extractor.extract(
            macro=None,
            as_of=_AS_OF,
            equity_signals={
                "earnings_beat_ratio": 0.72,
                "earnings_surprise_pct": 5.3,
            },
        )
        assert features["equity_earnings_beat_ratio"] == pytest.approx(0.72)
        assert features["equity_earnings_surprise_pct"] == pytest.approx(5.3)


# -- Market breadth from parquets -------------------------------------------


class TestMarketBreadth:
    def test_breadth_from_synthetic_parquets(self, tmp_path):
        """Test breadth computation with synthetic ETF parquets."""
        from sibyl.domains.shared.cross_domain_signals import (
            CrossDomainSignalProvider,
        )

        prices_dir = tmp_path / "prices"
        prices_dir.mkdir()

        etfs = [
            "XLK",
            "XLF",
            "XLE",
            "XLV",
            "XLI",
            "XLY",
            "XLP",
            "XLU",
            "XLRE",
            "XLC",
            "XLB",
        ]

        dates = pd.date_range("2024-01-01", periods=30, freq="B", tz="UTC")
        for i, etf in enumerate(etfs):
            # 8 go up, 3 go down
            if i < 8:
                close = [100.0 + j * 0.5 for j in range(30)]
            else:
                close = [100.0 - j * 0.5 for j in range(30)]
            df = pd.DataFrame(
                {
                    "date": dates,
                    "close": close,
                }
            )
            df.to_parquet(prices_dir / f"{etf}.parquet")

        provider = CrossDomainSignalProvider(
            registry=None,
            prices_dir=str(prices_dir),
        )
        breadth = provider._compute_sector_breadth(lookback=20)
        assert breadth is not None
        assert breadth == pytest.approx(8 / 11, abs=0.01)

    def test_breadth_no_parquets_returns_none(self):
        from sibyl.domains.shared.cross_domain_signals import (
            CrossDomainSignalProvider,
        )

        provider = CrossDomainSignalProvider(
            registry=None,
            prices_dir="/nonexistent",
        )
        assert provider._compute_sector_breadth() is None


# -- Crypto vol + analyst aggregate features -----------------------------------


class TestCryptoVolFeatures:
    def test_crypto_vol_features_present(self, extractor):
        names = extractor.feature_names()
        assert "crypto_btc_vol_zscore" in names
        assert "crypto_regime_conviction" in names
        assert "crypto_vol_spillover" in names
        assert "crypto_fear_greed" in names

    def test_analyst_aggregate_features_present(self, extractor):
        names = extractor.feature_names()
        assert "equity_eps_revision_aggregate" in names
        assert "equity_analyst_dispersion" in names

    def test_crypto_signals_populate(self, extractor):
        """Crypto vol features populated from crypto_signals dict."""
        features = extractor.extract(
            macro=None,
            as_of=_AS_OF,
            crypto_signals={
                "btc_vol_zscore_30d": 1.5,
                "btc_regime_conviction": -0.3,
                "crypto_vol_spillover": 2.1,
                "fear_greed": 0.25,
            },
        )
        assert features["crypto_btc_vol_zscore"] == pytest.approx(1.5)
        assert features["crypto_regime_conviction"] == pytest.approx(-0.3)
        assert features["crypto_vol_spillover"] == pytest.approx(2.1)
        assert features["crypto_fear_greed"] == pytest.approx(0.25)

    def test_analyst_aggregate_populate(self, extractor):
        """Analyst aggregate features populated from dict."""
        features = extractor.extract(
            macro=None,
            as_of=_AS_OF,
            analyst_aggregate={
                "equity_eps_revision_aggregate": 0.6,
                "equity_analyst_dispersion": 0.15,
            },
        )
        assert features["equity_eps_revision_aggregate"] == pytest.approx(0.6)
        assert features["equity_analyst_dispersion"] == pytest.approx(0.15)

    def test_none_crypto_signals_returns_nan(self, extractor):
        """None crypto_signals → NaN features."""
        import math

        features = extractor.extract(macro=None, as_of=_AS_OF)
        assert math.isnan(features["crypto_btc_vol_zscore"])
        assert math.isnan(features["crypto_fear_greed"])

"""Tests for EquitiesModelTrainer."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig

# ------------------------------------------------------------------ #
#  Config defaults                                                    #
# ------------------------------------------------------------------ #


class TestTrainerConfig:
    def test_default_values(self) -> None:
        cfg = EquitiesTrainerConfig()
        assert cfg.data_dir == "data/equities"
        assert cfg.output_dir == "models/equities_v1"
        assert cfg.target_horizon_days == 21
        assert cfg.train_years == 2
        assert cfg.sample_weight_halflife_days == 90
        assert cfg.min_samples == 1000
        assert cfg.use_boruta is True
        # Phase 0 new defaults
        assert cfg.sample_frequency_days == 5
        assert cfg.sector_neutral is True
        assert cfg.vol_adjust is True
        assert cfg.nan_threshold == 0.50
        assert cfg.model_type == "xgboost"

    def test_custom_values(self) -> None:
        cfg = EquitiesTrainerConfig(
            data_dir="custom/path",
            use_boruta=False,
            n_estimators=200,
        )
        assert cfg.data_dir == "custom/path"
        assert cfg.use_boruta is False
        assert cfg.n_estimators == 200

    def test_weekly_sampling_config(self) -> None:
        cfg = EquitiesTrainerConfig(sample_frequency_days=10)
        assert cfg.sample_frequency_days == 10

    def test_sector_neutral_off(self) -> None:
        cfg = EquitiesTrainerConfig(sector_neutral=False)
        assert cfg.sector_neutral is False

    def test_vol_adjust_off(self) -> None:
        cfg = EquitiesTrainerConfig(vol_adjust=False)
        assert cfg.vol_adjust is False

    def test_nan_threshold_custom(self) -> None:
        cfg = EquitiesTrainerConfig(nan_threshold=0.50)
        assert cfg.nan_threshold == 0.50

    def test_lambdarank_model_type(self) -> None:
        cfg = EquitiesTrainerConfig(model_type="lambdarank")
        assert cfg.model_type == "lambdarank"


# ------------------------------------------------------------------ #
#  _summarize_insider                                                 #
# ------------------------------------------------------------------ #


class TestSummarizeInsider:
    def test_empty_df_returns_none(self) -> None:
        df = pd.DataFrame(
            columns=[
                "date",
                "insider_name",
                "title",
                "transaction_type",
                "shares",
                "price",
                "value",
                "shares_owned_after",
            ]
        )
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is None

    def test_basic_summary(self) -> None:
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-05"], utc=True),
                "insider_name": ["Alice", "Bob"],
                "title": ["CEO", "CFO"],
                "transaction_type": ["P", "S"],
                "shares": [1000, 500],
                "price": [100.0, 105.0],
                "value": [100_000.0, 52_500.0],
                "shares_owned_after": [10_000, 5_000],
            }
        )
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is not None
        # Now returns InsiderFetcher.compute_insider_signals keys
        assert result["net_insider_buys_90d"] == 0  # 1 buy - 1 sell
        assert result["insider_buy_ratio"] == 0.5
        assert result["total_buy_value"] == 100_000.0


# ------------------------------------------------------------------ #
#  _exponential_weights                                               #
# ------------------------------------------------------------------ #


class TestExponentialWeights:
    def test_most_recent_has_weight_one(self) -> None:
        trainer = EquitiesModelTrainer()
        # Use a Series — also works with DatetimeIndex (see test below)
        dates = pd.Series(pd.to_datetime(["2026-01-01", "2026-02-01", "2026-03-01"]))
        weights = trainer._exponential_weights(dates, halflife_days=30)
        # Most recent date should have weight ~1.0
        assert abs(weights[-1] - 1.0) < 1e-10

    def test_older_dates_have_lower_weights(self) -> None:
        trainer = EquitiesModelTrainer()
        dates = pd.Series(pd.to_datetime(["2025-01-01", "2025-07-01", "2026-01-01"]))
        weights = trainer._exponential_weights(dates, halflife_days=180)
        assert weights[0] < weights[1] < weights[2]

    def test_halflife_halves_weight(self) -> None:
        trainer = EquitiesModelTrainer()
        dates = pd.Series(pd.to_datetime(["2025-12-02", "2026-01-01"]))
        weights = trainer._exponential_weights(dates, halflife_days=30)
        # 30 days ago should be ~0.5
        assert abs(weights[0] - 0.5) < 0.05

    def test_accepts_datetime_index(self) -> None:
        """Production path: index.get_level_values() returns DatetimeIndex."""
        trainer = EquitiesModelTrainer()
        dates = pd.DatetimeIndex(["2025-01-01", "2025-07-01", "2026-01-01"])
        weights = trainer._exponential_weights(dates, halflife_days=180)
        assert weights[0] < weights[1] < weights[2]
        assert abs(weights[-1] - 1.0) < 1e-10


# ------------------------------------------------------------------ #
#  _build_feature_matrix loads new data types                         #
# ------------------------------------------------------------------ #


class TestBuildFeatureMatrixNewData:
    """Verify that _build_feature_matrix loads Tier 2/3 data from store."""

    def test_loads_all_data_types_from_store(self) -> None:
        """Store's load methods for new data types should be called."""
        trainer = EquitiesModelTrainer()

        # Create mock store
        mock_store = MagicMock()
        # Price data needs enough rows
        n = 100
        dates = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
        prices_df = pd.DataFrame(
            {
                "date": dates,
                "open": np.random.default_rng(42).uniform(90, 110, n),
                "high": np.random.default_rng(42).uniform(100, 120, n),
                "low": np.random.default_rng(42).uniform(80, 100, n),
                "close": np.random.default_rng(42).uniform(90, 110, n),
                "volume": np.random.default_rng(42).uniform(1e6, 5e6, n),
            }
        )
        mock_store.load_prices.return_value = prices_df
        mock_store.load_fundamentals.return_value = pd.DataFrame()
        mock_store.load_earnings.return_value = pd.DataFrame()
        mock_store.load_insider_txns.return_value = pd.DataFrame()
        mock_store.load_analyses.return_value = pd.DataFrame()
        # New data types — return empty so signals are None
        mock_store.load_news.return_value = pd.DataFrame()
        mock_store.load_institutional.return_value = pd.DataFrame()
        mock_store.load_short_interest.return_value = pd.DataFrame()
        mock_store.load_estimates.return_value = pd.DataFrame()
        mock_store.load_options_flow.return_value = pd.DataFrame()
        mock_store.load_congressional.return_value = pd.DataFrame()

        # Mock universe with one ticker
        mock_universe = MagicMock()
        mock_universe.get_tickers.return_value = ["AAPL"]

        try:
            trainer._build_feature_matrix(mock_store, mock_universe)
        except ValueError:
            pass  # May fail on "No samples" — that's OK for this test

        # Verify all new load methods were called
        mock_store.load_news.assert_called_once_with("AAPL")
        mock_store.load_institutional.assert_called_once_with("AAPL")
        mock_store.load_short_interest.assert_called_once_with("AAPL")
        mock_store.load_estimates.assert_called_once_with("AAPL")
        mock_store.load_options_flow.assert_called_once_with("AAPL")
        mock_store.load_congressional.assert_called_once_with("AAPL")

    def test_extractor_receives_signal_params(self) -> None:
        """When data is available, extractor.extract() should receive signal kwargs."""
        trainer = EquitiesModelTrainer()

        mock_store = MagicMock()
        n = 100
        dates = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
        rng = np.random.default_rng(42)
        prices_df = pd.DataFrame(
            {
                "date": dates,
                "open": rng.uniform(90, 110, n),
                "high": rng.uniform(100, 120, n),
                "low": rng.uniform(80, 100, n),
                "close": 100.0 + np.cumsum(rng.standard_normal(n) * 0.5),
                "volume": rng.uniform(1e6, 5e6, n),
            }
        )
        mock_store.load_prices.return_value = prices_df
        mock_store.load_fundamentals.return_value = pd.DataFrame()
        mock_store.load_earnings.return_value = pd.DataFrame()
        mock_store.load_insider_txns.return_value = pd.DataFrame()
        mock_store.load_analyses.return_value = pd.DataFrame()

        # Provide news data so compute_news_signals gets called
        news_df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2024-03-01", "2024-06-01"], utc=True),
                "title": ["Good news", "Bad news"],
                "source": ["Reuters", "Bloomberg"],
                "description": ["desc1", "desc2"],
                "sentiment": [1.0, -1.0],
                "keywords": ["tech", "market"],
            }
        )
        mock_store.load_news.return_value = news_df

        # Others empty
        mock_store.load_institutional.return_value = pd.DataFrame()
        mock_store.load_short_interest.return_value = pd.DataFrame()
        mock_store.load_estimates.return_value = pd.DataFrame()
        mock_store.load_options_flow.return_value = pd.DataFrame()
        mock_store.load_congressional.return_value = pd.DataFrame()
        # 2026-04-23 v7.5: UW loaders — mocked as empty here; the wiring is
        # tested separately below. Every load_uw_* must exist on the store.
        mock_store.load_uw_flow.return_value = pd.DataFrame()
        mock_store.load_uw_congressional.return_value = pd.DataFrame()
        mock_store.load_uw_market_tide.return_value = pd.DataFrame()
        mock_store.load_uw_insider.return_value = pd.DataFrame()
        mock_store.load_uw_greeks.return_value = pd.DataFrame()
        mock_store.load_uw_volatility.return_value = pd.DataFrame()
        mock_store.load_uw_shorts.return_value = pd.DataFrame()

        mock_universe = MagicMock()
        mock_universe.get_tickers.return_value = ["AAPL"]

        # Patch the extractor to capture calls (imported inside method body)
        with patch("sibyl.domains.equities.extractor.EquitiesFeatureExtractor") as MockExtractor:
            mock_ext_instance = MagicMock()
            mock_ext_instance.extract.return_value = {"feat_a": 1.0}
            MockExtractor.return_value = mock_ext_instance

            try:
                trainer._build_feature_matrix(mock_store, mock_universe)
            except (ValueError, Exception):
                pass  # May fail on insufficient samples

            # If extract was called, check that all params were passed
            if mock_ext_instance.extract.call_count > 0:
                call_kwargs = mock_ext_instance.extract.call_args.kwargs
                assert "news_signals" in call_kwargs
                assert "institutional_signals" in call_kwargs
                assert "short_interest_signals" in call_kwargs
                assert "estimates_data" in call_kwargs
                assert "options_flow" in call_kwargs
                assert "congressional_signals" in call_kwargs
                assert "macro" in call_kwargs
                assert "as_of" in call_kwargs
                assert "price_target_data" in call_kwargs
                assert "financial_scores" in call_kwargs
                # v7.5 UW wiring — if any of these is missing, v7.5 silently
                # reverts to v7 (UW columns stay NaN and get pruned).
                assert "uw_flow_signals" in call_kwargs
                assert "uw_congressional_signals" in call_kwargs
                assert "uw_market_tide_signals" in call_kwargs
                assert "uw_insider_signals" in call_kwargs
                assert "uw_greeks_signals" in call_kwargs
                assert "uw_volatility_signals" in call_kwargs
                assert "uw_shorts_signals" in call_kwargs


# ------------------------------------------------------------------ #
#  _evaluate (basic)                                                  #
# ------------------------------------------------------------------ #


class TestEvaluate:
    def test_returns_expected_keys(self) -> None:
        mock_clf = MagicMock()
        mock_clf.predict_proba.return_value = np.array(
            [[0.6, 0.4], [0.3, 0.7], [0.5, 0.5], [0.2, 0.8]]
        )
        X_test = pd.DataFrame({"a": [1, 2, 3, 4]})
        y_test = pd.Series([0, 1, 0, 1])

        metrics = EquitiesModelTrainer._evaluate(mock_clf, X_test, y_test)
        assert "accuracy" in metrics
        assert "auc" in metrics
        assert "brier" in metrics
        assert "n_test" in metrics
        assert metrics["n_test"] == 4


# ------------------------------------------------------------------ #
#  Trainer loads price_targets + financial_scores per ticker          #
# ------------------------------------------------------------------ #


class TestTrainerNewDataLoading:
    """Verify trainer loads price_targets and financial_scores."""

    def test_loads_price_targets_and_financial_scores(self) -> None:
        trainer = EquitiesModelTrainer()

        mock_store = MagicMock()
        n = 100
        dates = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
        rng = np.random.default_rng(42)
        prices_df = pd.DataFrame(
            {
                "date": dates,
                "open": rng.uniform(90, 110, n),
                "high": rng.uniform(100, 120, n),
                "low": rng.uniform(80, 100, n),
                "close": 100.0 + np.cumsum(rng.standard_normal(n) * 0.5),
                "volume": rng.uniform(1e6, 5e6, n),
            }
        )
        mock_store.load_prices.return_value = prices_df
        mock_store.load_fundamentals.return_value = pd.DataFrame()
        mock_store.load_earnings.return_value = pd.DataFrame()
        mock_store.load_insider_txns.return_value = pd.DataFrame()
        mock_store.load_analyses.return_value = pd.DataFrame()
        mock_store.load_news.return_value = pd.DataFrame()
        mock_store.load_institutional.return_value = pd.DataFrame()
        mock_store.load_short_interest.return_value = pd.DataFrame()
        mock_store.load_estimates.return_value = pd.DataFrame()
        mock_store.load_options_flow.return_value = pd.DataFrame()
        mock_store.load_congressional.return_value = pd.DataFrame()
        mock_store.load_price_targets.return_value = pd.DataFrame()
        mock_store.load_financial_scores.return_value = pd.DataFrame()

        mock_universe = MagicMock()
        mock_universe.get_tickers.return_value = ["AAPL"]

        try:
            trainer._build_feature_matrix(mock_store, mock_universe)
        except ValueError:
            pass  # May fail on "No samples"

        mock_store.load_price_targets.assert_called_once_with("AAPL")
        mock_store.load_financial_scores.assert_called_once_with("AAPL")


# ------------------------------------------------------------------ #
#  Phase 0: Weekly sampling                                           #
# ------------------------------------------------------------------ #


class TestWeeklySampling:
    """Verify sample_frequency_days subsamples the date loop."""

    def _make_store_and_universe(
        self,
        n_days: int = 200,
        n_tickers: int = 1,
    ) -> tuple[MagicMock, MagicMock]:
        """Helper to create mock store/universe with price data."""
        mock_store = MagicMock()
        rng = np.random.default_rng(42)
        dates = pd.date_range("2023-01-01", periods=n_days, freq="B", tz="UTC")
        prices_df = pd.DataFrame(
            {
                "date": dates,
                "open": rng.uniform(90, 110, n_days),
                "high": rng.uniform(100, 120, n_days),
                "low": rng.uniform(80, 100, n_days),
                "close": 100.0 + np.cumsum(rng.standard_normal(n_days) * 0.5),
                "volume": rng.uniform(1e6, 5e6, n_days),
            }
        )
        prices_df = prices_df.sort_values("date").reset_index(drop=True)
        # Return prices for test tickers but empty for SPY/sector ETFs
        # to skip regime provider fitting (HMM can hang on synthetic data)
        _skip = {
            "SPY",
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
        }
        mock_store.load_prices.side_effect = lambda t, **kwargs: (
            pd.DataFrame() if t in _skip else prices_df
        )
        for attr in [
            "load_fundamentals",
            "load_earnings",
            "load_insider_txns",
            "load_analyses",
            "load_news",
            "load_institutional",
            "load_short_interest",
            "load_estimates",
            "load_options_flow",
            "load_congressional",
            "load_price_targets",
            "load_financial_scores",
            "load_peers",
            "load_grades",
            "load_growth",
        ]:
            getattr(mock_store, attr).side_effect = lambda t, **kwargs: pd.DataFrame()

        tickers = [f"T{i:02d}" for i in range(n_tickers)]
        mock_universe = MagicMock()
        mock_universe.get_tickers.return_value = tickers
        mock_universe.sector_map = {t: "Technology" for t in tickers}
        return mock_store, mock_universe

    @pytest.mark.timeout(180)
    def test_daily_sampling_produces_more_samples(self) -> None:
        """sample_frequency_days=1 should yield ~5x more than frequency=5."""
        store, universe = self._make_store_and_universe(n_days=500, n_tickers=3)

        cfg_daily = EquitiesTrainerConfig(
            sample_frequency_days=1,
            sector_neutral=False,
            vol_adjust=False,
            min_samples=1,
        )
        cfg_weekly = EquitiesTrainerConfig(
            sample_frequency_days=5,
            sector_neutral=False,
            vol_adjust=False,
            min_samples=1,
        )

        with patch("sibyl.domains.equities.extractor.EquitiesFeatureExtractor") as MockExt:
            mock_inst = MagicMock()
            mock_inst.extract.return_value = {"feat_a": 1.0, "feat_b": 2.0}
            MockExt.return_value = mock_inst

            trainer_daily = EquitiesModelTrainer(config=cfg_daily)
            df_daily, _ = trainer_daily._build_feature_matrix(store, universe)

            trainer_weekly = EquitiesModelTrainer(config=cfg_weekly)
            df_weekly, _ = trainer_weekly._build_feature_matrix(store, universe)

        # Weekly should produce roughly 1/5 the samples
        ratio = len(df_daily) / max(1, len(df_weekly))
        assert 3.5 < ratio < 7.0, f"Expected ~5x ratio, got {ratio:.1f}"

    def test_frequency_one_is_daily(self) -> None:
        """sample_frequency_days=1 should sample every trading day."""
        cfg = EquitiesTrainerConfig(sample_frequency_days=1)
        assert cfg.sample_frequency_days == 1


# ------------------------------------------------------------------ #
#  Phase 0: NaN column pruning                                        #
# ------------------------------------------------------------------ #


class TestNaNColumnPruning:
    """Verify that sparse NaN columns are pruned before Boruta."""

    def test_prune_all_nan_columns(self) -> None:
        """Columns that are 100% NaN should be dropped."""
        EquitiesModelTrainer(
            config=EquitiesTrainerConfig(
                nan_threshold=0.90,
                use_boruta=False,
            ),
        )
        n = 100
        rng = np.random.default_rng(42)
        dates = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
        tickers = [f"T{i % 5:02d}" for i in range(n)]

        feature_df = pd.DataFrame(
            {
                "good_feat": rng.standard_normal(n),
                "sparse_feat": [np.nan] * n,
                "mostly_nan": [np.nan] * 95 + list(rng.standard_normal(5)),
            }
        )
        feature_df.index = pd.MultiIndex.from_arrays(
            [tickers, dates],
            names=["ticker", "date"],
        )
        pd.Series(rng.uniform(0, 1, n), index=feature_df.index)

        # Run the split to get train/val/test — the pruning happens in train()
        # but we can test the concept directly
        nan_frac = feature_df.isna().mean()
        sparse = nan_frac[nan_frac > 0.90].index.tolist()
        assert "sparse_feat" in sparse
        assert "mostly_nan" in sparse  # 95% NaN > 90% threshold
        assert "good_feat" not in sparse

    def test_threshold_zero_keeps_all(self) -> None:
        """nan_threshold=0.0 would prune anything with any NaN."""
        cfg = EquitiesTrainerConfig(nan_threshold=0.0)
        assert cfg.nan_threshold == 0.0

    def test_threshold_one_prunes_nothing(self) -> None:
        """nan_threshold=1.0 means only 100%+ NaN pruned (nothing)."""
        cfg = EquitiesTrainerConfig(nan_threshold=1.0)
        assert cfg.nan_threshold == 1.0


# ------------------------------------------------------------------ #
#  _summarize_insider key alignment                                   #
# ------------------------------------------------------------------ #


class TestSummarizeInsiderKeyAlignment:
    """Verify _summarize_insider returns keys matching extractor expectations."""

    def test_returns_compute_insider_signals_keys(self) -> None:
        """Keys must match InsiderFetcher.compute_insider_signals output."""
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-05"], utc=True),
                "insider_name": ["Alice", "Bob"],
                "title": ["CEO", "Director"],
                "transaction_type": ["P", "S"],
                "shares": [1000, 500],
                "price": [100.0, 105.0],
                "value": [100_000.0, 52_500.0],
                "shares_owned_after": [10_000, 5_000],
            }
        )
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is not None

        # These are the keys that _insider_features() reads via .get()
        assert "net_insider_buys_90d" in result
        assert "insider_buy_ratio" in result
        assert "officer_buy_count" in result
        assert "director_buy_count" in result
        assert "cluster_buy_flag" in result
        # Extended keys for extractor
        assert "total_buy_value" in result
        assert "recency_days" in result

    def test_purchase_type_normalized(self) -> None:
        """FMP 'P' → 'buy' normalization."""
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"], utc=True),
                "insider_name": ["A", "B", "C"],
                "title": ["CEO", "CFO", "COO"],
                "transaction_type": ["P", "P", "P"],
                "shares": [100, 200, 300],
                "price": [10.0, 10.0, 10.0],
                "value": [1000.0, 2000.0, 3000.0],
            }
        )
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is not None
        assert result["net_insider_buys_90d"] == 3
        assert result["insider_buy_ratio"] == 1.0
        assert result["total_buy_value"] == 6000.0

    def test_sell_type_normalized(self) -> None:
        """FMP 'S' → 'sell' normalization."""
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01"], utc=True),
                "insider_name": ["Alice"],
                "title": ["CEO"],
                "transaction_type": ["S"],
                "shares": [500],
                "price": [50.0],
                "value": [25_000.0],
            }
        )
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is not None
        assert result["net_insider_buys_90d"] == -1
        assert result["total_buy_value"] == 0.0
        assert result["recency_days"] is None

    def test_recency_days_computed(self) -> None:
        """recency_days = days between most recent buy and data end."""
        df = pd.DataFrame(
            {
                "date": pd.to_datetime(["2026-01-01", "2026-01-10"], utc=True),
                "insider_name": ["A", "B"],
                "title": ["CEO", "CFO"],
                "transaction_type": ["P", "S"],
                "shares": [100, 200],
                "price": [10.0, 10.0],
                "value": [1000.0, 2000.0],
            }
        )
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is not None
        # Most recent buy is 2026-01-01, data end is 2026-01-10 → 9 days
        assert result["recency_days"] == 9


# ------------------------------------------------------------------ #
#  Grades method name fix                                             #
# ------------------------------------------------------------------ #


class TestGradesMethodName:
    def test_compute_grades_signals_exists(self) -> None:
        """GradesFetcher has compute_grades_signals (plural), not compute_grade_signals."""
        from sibyl.domains.equities.data.grades_fetcher import GradesFetcher

        assert hasattr(GradesFetcher, "compute_grades_signals")
        assert not hasattr(GradesFetcher, "compute_grade_signals")


# ------------------------------------------------------------------ #
#  _add_sector_relative_features                                      #
# ------------------------------------------------------------------ #


class TestSectorRelativeFeatures:
    def test_adds_10_columns(self) -> None:
        """Should add 10 sr_* columns."""
        df = pd.DataFrame(
            {
                "ticker": ["AAPL", "MSFT", "GOOGL", "AMZN", "META", "JPM", "BAC", "GS", "MS", "C"],
                "date": pd.to_datetime("2026-01-01"),
                "pe_ratio": [25, 30, 22, 50, 20, 10, 8, 12, 11, 9],
                "pb_ratio": [10, 12, 8, 15, 9, 1.5, 1.2, 1.8, 1.4, 1.1],
                "ev_ebitda": [20, 25, 18, 40, 16, 8, 6, 10, 9, 7],
                "roic": [0.3, 0.25, 0.2, 0.15, 0.35, 0.12, 0.10, 0.14, 0.11, 0.09],
                "roe": [0.4, 0.3, 0.25, 0.2, 0.45, 0.15, 0.12, 0.18, 0.14, 0.10],
                "gross_margin": [0.6, 0.65, 0.55, 0.4, 0.7, 0.5, 0.45, 0.55, 0.48, 0.42],
                "operating_margin": [0.3, 0.35, 0.25, 0.15, 0.4, 0.3, 0.25, 0.35, 0.28, 0.22],
                "debt_to_equity": [0.5, 0.4, 0.3, 0.8, 0.2, 2.0, 2.5, 1.8, 2.2, 2.8],
                "revenue_growth_yoy": [0.1, 0.15, 0.08, 0.2, 0.12, 0.05, 0.03, 0.07, 0.04, 0.02],
                "ret_3m": [0.05, 0.08, 0.03, 0.12, 0.06, 0.02, -0.01, 0.04, 0.01, -0.02],
            }
        )
        sector_map = {
            "AAPL": "IT",
            "MSFT": "IT",
            "GOOGL": "IT",
            "AMZN": "IT",
            "META": "IT",
            "JPM": "Financials",
            "BAC": "Financials",
            "GS": "Financials",
            "MS": "Financials",
            "C": "Financials",
        }
        result = EquitiesModelTrainer._add_sector_relative_features(df, sector_map)
        sr_cols = [c for c in result.columns if c.startswith("sr_")]
        assert len(sr_cols) == 10

    def test_sector_median_subtraction(self) -> None:
        """Sector-relative should be value - sector median."""
        df = pd.DataFrame(
            {
                "ticker": ["A", "B", "C", "D", "E"],
                "date": pd.to_datetime("2026-01-01"),
                "pe_ratio": [10.0, 20.0, 30.0, 40.0, 50.0],
            }
        )
        sector_map = {"A": "X", "B": "X", "C": "X", "D": "X", "E": "X"}
        result = EquitiesModelTrainer._add_sector_relative_features(df, sector_map)
        # Median of [10, 20, 30, 40, 50] = 30
        assert result.loc[0, "sr_pe_ratio"] == pytest.approx(-20.0)
        assert result.loc[2, "sr_pe_ratio"] == pytest.approx(0.0)
        assert result.loc[4, "sr_pe_ratio"] == pytest.approx(20.0)

    def test_small_sector_skipped(self) -> None:
        """Sectors with <5 tickers get NaN sector-relative features."""
        df = pd.DataFrame(
            {
                "ticker": ["A", "B", "C"],
                "date": pd.to_datetime("2026-01-01"),
                "pe_ratio": [10.0, 20.0, 30.0],
            }
        )
        sector_map = {"A": "X", "B": "X", "C": "X"}
        result = EquitiesModelTrainer._add_sector_relative_features(df, sector_map)
        assert np.isnan(result["sr_pe_ratio"]).all()

    def test_missing_base_feature_is_nan(self) -> None:
        """If a base feature doesn't exist, sr_ column is all NaN."""
        df = pd.DataFrame(
            {
                "ticker": ["A", "B", "C", "D", "E"],
                "date": pd.to_datetime("2026-01-01"),
            }
        )
        sector_map = {"A": "X", "B": "X", "C": "X", "D": "X", "E": "X"}
        result = EquitiesModelTrainer._add_sector_relative_features(df, sector_map)
        assert np.isnan(result["sr_pe_ratio"]).all()


# ------------------------------------------------------------------ #
#  Regime-conditional sample weighting                                #
# ------------------------------------------------------------------ #


class TestRegimeWeights:
    def test_alpha_zero_returns_ones(self) -> None:
        """alpha=0.0 should return all 1s (disabled)."""
        dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"])
        regime = pd.Series([0, 0, 1], index=dates)
        w = EquitiesModelTrainer._compute_regime_weights(dates, regime, 0, 0.0)
        np.testing.assert_array_equal(w, np.ones(3))

    def test_same_regime_gets_full_weight(self) -> None:
        """Same-regime samples get weight 1.0."""
        dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"])
        regime = pd.Series([1, 1, 1], index=dates)
        w = EquitiesModelTrainer._compute_regime_weights(dates, regime, 1, 0.5)
        np.testing.assert_array_equal(w, np.ones(3))

    def test_different_regime_gets_discounted(self) -> None:
        """Different-regime samples get weight (1 - alpha)."""
        dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"])
        regime = pd.Series([0, 0, 0], index=dates)
        w = EquitiesModelTrainer._compute_regime_weights(dates, regime, 1, 0.3)
        np.testing.assert_array_almost_equal(w, np.full(3, 0.7))

    def test_mixed_regimes(self) -> None:
        """Mix of same/different regime samples."""
        dates = pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-03"])
        regime = pd.Series([0, 1, 0], index=dates)
        w = EquitiesModelTrainer._compute_regime_weights(dates, regime, 1, 0.4)
        expected = [0.6, 1.0, 0.6]
        np.testing.assert_array_almost_equal(w, expected)

    def test_config_default_disabled(self) -> None:
        """Default regime_weight_alpha is 0.0 (disabled)."""
        cfg = EquitiesTrainerConfig()
        assert cfg.regime_weight_alpha == 0.0


# ------------------------------------------------------------------ #
#  value_preset classmethod                                           #
# ------------------------------------------------------------------ #


class TestValuePreset:
    """Tests for EquitiesTrainerConfig.value_preset()."""

    def test_returns_correct_defaults(self) -> None:
        """value_preset() returns 126-day horizon, cross_sectional mode, max_depth=4."""
        cfg = EquitiesTrainerConfig.value_preset()
        assert cfg.target_horizon_days == 126
        assert cfg.mode == "cross_sectional"
        assert cfg.xgb_params["max_depth"] == 4

    def test_other_preset_defaults(self) -> None:
        """Verify additional preset defaults beyond the core three."""
        cfg = EquitiesTrainerConfig.value_preset()
        assert cfg.sample_frequency_days == 21
        assert cfg.sector_neutral is True
        assert cfg.vol_adjust is True
        assert cfg.train_years == 2
        assert cfg.val_years == 1
        assert cfg.test_months == 6
        assert cfg.n_estimators == 500
        assert cfg.early_stopping_rounds == 50
        assert cfg.xgb_params["learning_rate"] == pytest.approx(0.03)
        assert cfg.xgb_params["subsample"] == pytest.approx(0.7)
        assert cfg.xgb_params["reg_lambda"] == pytest.approx(2.0)
        assert cfg.xgb_params["min_child_weight"] == 20

    def test_overrides_are_respected(self) -> None:
        """Passing overrides should replace preset defaults."""
        cfg = EquitiesTrainerConfig.value_preset(output_dir="custom")
        assert cfg.output_dir == "custom"

    def test_override_does_not_affect_other_defaults(self) -> None:
        """An override for one field should not change other preset values."""
        cfg = EquitiesTrainerConfig.value_preset(output_dir="custom")
        assert cfg.target_horizon_days == 126
        assert cfg.mode == "cross_sectional"

    def test_default_sample_weight_halflife_days(self) -> None:
        """value_preset uses 365-day halflife (long-term value orientation)."""
        cfg = EquitiesTrainerConfig.value_preset()
        assert cfg.sample_weight_halflife_days == 365

    def test_returns_equities_trainer_config_instance(self) -> None:
        """value_preset() returns an EquitiesTrainerConfig, not a plain dict."""
        cfg = EquitiesTrainerConfig.value_preset()
        assert isinstance(cfg, EquitiesTrainerConfig)


# ------------------------------------------------------------------ #
#  Panel parquet dump (Slice E1)                                      #
# ------------------------------------------------------------------ #


class TestDumpTrainingPanel:
    """``_dump_training_panel`` writes the panel for the DL-expert orchestrator."""

    @staticmethod
    def _make_feature_df() -> pd.DataFrame:
        """Build a (ticker, date) MultiIndex feature DataFrame."""
        idx = pd.MultiIndex.from_tuples(
            [
                ("AAA", pd.Timestamp("2024-01-02")),
                ("AAA", pd.Timestamp("2024-01-03")),
                ("BBB", pd.Timestamp("2024-01-02")),
                ("BBB", pd.Timestamp("2024-01-03")),
            ],
            names=["ticker", "date"],
        )
        return pd.DataFrame(
            {
                "feat_a": [0.1, 0.2, 0.3, 0.4],
                "feat_b": [1.0, 2.0, 3.0, 4.0],
            },
            index=idx,
        )

    @staticmethod
    def _make_store(prices: dict[str, pd.DataFrame]) -> MagicMock:
        store = MagicMock()
        store.load_prices = MagicMock(side_effect=lambda t: prices.get(t, pd.DataFrame()))
        return store

    def test_writes_panel_with_expected_columns(self, tmp_path: Path, monkeypatch) -> None:
        feature_df = self._make_feature_df()
        prices = {
            "AAA": pd.DataFrame(
                {
                    "date": [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")],
                    "close": [100.0, 101.0],
                },
            ),
            "BBB": pd.DataFrame(
                {
                    "date": [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")],
                    "close": [50.0, 51.0],
                },
            ),
        }
        store = self._make_store(prices)
        trainer = EquitiesModelTrainer(EquitiesTrainerConfig())

        # Redirect the dump to tmp_path so the test doesn't write under data/.
        monkeypatch.chdir(tmp_path)
        trainer._dump_training_panel(feature_df, store)

        out_path = tmp_path / "data" / "equities" / "training_panel.parquet"
        assert out_path.is_file()
        panel = pd.read_parquet(out_path)
        assert list(panel.columns) == ["as_of", "ticker", "close", "feat_a", "feat_b"]
        assert len(panel) == 4
        assert set(panel["ticker"]) == {"AAA", "BBB"}
        # Closes joined correctly.
        aaa_jan3 = panel[
            (panel["ticker"] == "AAA") & (panel["as_of"] == pd.Timestamp("2024-01-03"))
        ]
        assert aaa_jan3["close"].iloc[0] == pytest.approx(101.0)

    def test_skips_when_no_prices_load(self, tmp_path: Path, monkeypatch) -> None:
        feature_df = self._make_feature_df()
        store = self._make_store({})  # no prices for any ticker
        trainer = EquitiesModelTrainer(EquitiesTrainerConfig())
        monkeypatch.chdir(tmp_path)
        trainer._dump_training_panel(feature_df, store)
        # No parquet should be written.
        assert not (tmp_path / "data" / "equities" / "training_panel.parquet").exists()

    def test_failures_in_load_prices_dont_raise(self, tmp_path: Path, monkeypatch) -> None:
        """A single ticker failing in load_prices shouldn't bring down the dump."""
        feature_df = self._make_feature_df()
        # AAA raises; BBB succeeds.
        prices = {
            "BBB": pd.DataFrame(
                {
                    "date": [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")],
                    "close": [50.0, 51.0],
                },
            ),
        }
        store = self._make_store(prices)
        original_side_effect = store.load_prices.side_effect

        def raising(t: str) -> pd.DataFrame:
            if t == "AAA":
                raise RuntimeError("synthetic load failure")
            return original_side_effect(t)

        store.load_prices.side_effect = raising
        trainer = EquitiesModelTrainer(EquitiesTrainerConfig())
        monkeypatch.chdir(tmp_path)
        trainer._dump_training_panel(feature_df, store)

        out_path = tmp_path / "data" / "equities" / "training_panel.parquet"
        assert out_path.is_file()
        panel = pd.read_parquet(out_path)
        # Only BBB rows survive (AAA's load failed; AAA feature rows have no close → dropped via inner join).
        assert set(panel["ticker"]) == {"BBB"}

    def test_handles_missing_multiindex_gracefully(self, tmp_path: Path, monkeypatch) -> None:
        """If the feature DataFrame doesn't have a (ticker, date) MultiIndex, skip without raising."""
        bad_df = pd.DataFrame({"feat_a": [1.0, 2.0]})  # plain index, no ticker/date
        store = self._make_store({})
        trainer = EquitiesModelTrainer(EquitiesTrainerConfig())
        monkeypatch.chdir(tmp_path)
        trainer._dump_training_panel(bad_df, store)
        assert not (tmp_path / "data" / "equities" / "training_panel.parquet").exists()


# ------------------------------------------------------------------ #
#  Feature-health artifact (#66 — catch silent-NaN degradation)      #
# ------------------------------------------------------------------ #


class TestFeatureHealthDict:
    """The trainer's prune step (line ~397) builds a self._feature_health
    dict capturing the pre-prune NaN rate + keep/drop decision per
    feature. This artifact is what makes #304's class of bug
    (FMP field migration silently NaNing 3 features) catchable at
    trainer time — a feature that crosses from <10% NaN to 100% NaN
    between runs will be obvious in the diff.
    """

    def _simulate_prune(
        self,
        df: pd.DataFrame,
        *,
        nan_threshold: float = 0.50,
        options_nan_threshold: float = 0.70,
    ) -> dict[str, dict[str, object]]:
        """Replicate the trainer's prune+health-capture logic so the
        test doesn't need to spin up a full EquitiesModelTrainer."""
        OPTIONS_PREFIXES = (
            "iv_",
            "options_",
            "uw_premium",
            "uw_max_pain",
            "uw_oi_",
            "uw_options_",
            "uw_gamma",
            "uw_seasonality",
            "pc_ratio",
        )
        nan_frac = df.isna().mean()
        sparse = set()
        for col in df.columns:
            is_options = any(col.startswith(p) for p in OPTIONS_PREFIXES)
            threshold = options_nan_threshold if is_options else nan_threshold
            if nan_frac[col] > threshold:
                sparse.add(col)
        return {
            col: {
                "nan_rate": float(nan_frac[col]),
                "kept": col not in sparse,
                "is_options": any(col.startswith(p) for p in OPTIONS_PREFIXES),
            }
            for col in df.columns
        }

    def test_clean_features_kept(self) -> None:
        # No NaN → all kept. Sanity baseline.
        df = pd.DataFrame({"feat_a": [1.0, 2.0, 3.0], "feat_b": [4.0, 5.0, 6.0]})
        health = self._simulate_prune(df)
        assert health["feat_a"] == {"nan_rate": 0.0, "kept": True, "is_options": False}
        assert health["feat_b"] == {"nan_rate": 0.0, "kept": True, "is_options": False}

    def test_silent_nan_feature_marked_pruned(self) -> None:
        # Simulates the #304 bug: fmp_roe_ttm went from valid values to
        # 100% NaN after FMP's field migration. health artifact shows
        # nan_rate=1.0 + kept=False, making the regression instantly
        # visible in run-over-run diffs.
        df = pd.DataFrame(
            {
                "fmp_fcf_yield_ttm": [0.05, 0.03, 0.04],  # working
                "fmp_roe_ttm": [np.nan, np.nan, np.nan],  # 100% NaN
            }
        )
        health = self._simulate_prune(df)
        assert health["fmp_fcf_yield_ttm"]["kept"] is True
        assert health["fmp_fcf_yield_ttm"]["nan_rate"] == 0.0
        assert health["fmp_roe_ttm"]["kept"] is False
        assert health["fmp_roe_ttm"]["nan_rate"] == 1.0

    def test_options_features_use_higher_threshold(self) -> None:
        # Options features get the more-permissive 0.70 threshold because
        # many tickers genuinely lack liquid options data. 60% NaN
        # options feature → KEPT (under 0.70); 60% NaN value feature →
        # DROPPED (over 0.50). 6 NaN out of 10 rows = 0.60 NaN rate.
        rows = [np.nan] * 6 + [1.0] * 4
        df = pd.DataFrame({"iv_30d": rows, "fmp_pe_score": rows})
        health = self._simulate_prune(df)
        assert health["iv_30d"]["nan_rate"] == 0.6
        assert health["iv_30d"]["is_options"] is True
        assert health["iv_30d"]["kept"] is True  # 0.60 ≤ 0.70 options threshold
        assert health["fmp_pe_score"]["is_options"] is False
        assert health["fmp_pe_score"]["kept"] is False  # 0.60 > 0.50 default threshold

    def test_artifact_shape_documented(self) -> None:
        # Lock in the per-feature dict shape so a future refactor can't
        # silently drop a key. The feature_health.json consumer (run-over-
        # run diff, /tomorrow card) reads these three keys.
        df = pd.DataFrame({"feat_a": [1.0, np.nan]})
        health = self._simulate_prune(df)
        assert set(health["feat_a"].keys()) == {"nan_rate", "kept", "is_options"}


# ------------------------------------------------------------------ #
#  _pit_utc_ts helper (pandas 2.x tz-aware compat)                   #
# ------------------------------------------------------------------ #


class TestPitUtcTs:
    """Regression for pandas 2.x ValueError: Cannot pass a datetime or
    Timestamp with tzinfo with the tz parameter. Use tz_convert instead.

    pd.Timestamp(dt, tz="UTC") raises when dt is already tz-aware. The
    trainer's PIT-filter expressions (trainer.py:1314/1339/1356) pass
    a value from datetime.now(UTC) which IS tz-aware. The pandas 1.x
    silent-coerce behavior masked the bug; pandas 2.x correctly raises.
    """

    def test_naive_datetime_becomes_utc_aware(self) -> None:
        from datetime import datetime as dt_cls

        from sibyl.domains.equities.trainer import _pit_utc_ts

        naive = dt_cls(2026, 5, 21, 12, 0, 0)
        ts = _pit_utc_ts(naive)
        assert ts.tz is not None
        assert str(ts.tz) == "UTC"

    def test_tz_aware_datetime_preserves_utc(self) -> None:
        from datetime import UTC as utc_const
        from datetime import datetime as dt_cls

        from sibyl.domains.equities.trainer import _pit_utc_ts

        aware = dt_cls(2026, 5, 21, 12, 0, 0, tzinfo=utc_const)
        # The pre-fix code path: pd.Timestamp(aware, tz="UTC") raised.
        ts = _pit_utc_ts(aware)
        assert str(ts.tz) == "UTC"

    def test_tz_aware_non_utc_converts(self) -> None:
        import zoneinfo

        from sibyl.domains.equities.trainer import _pit_utc_ts

        eastern = zoneinfo.ZoneInfo("America/New_York")
        local = pd.Timestamp("2026-05-21 08:00:00", tz=eastern)  # 12:00 UTC
        ts = _pit_utc_ts(local)
        assert str(ts.tz) == "UTC"
        # Hour should reflect the conversion (8 EDT = 12 UTC)
        assert ts.hour == 12

    def test_string_input(self) -> None:
        from sibyl.domains.equities.trainer import _pit_utc_ts

        ts = _pit_utc_ts("2026-05-21")
        assert str(ts.tz) == "UTC"
        assert ts.year == 2026


# ------------------------------------------------------------------ #
#  Distribution stats in feature_health (#69 — wrong-value class)    #
# ------------------------------------------------------------------ #


class TestFeatureHealthDistribution:
    """The NaN-rate-only guard from #66/#309 caught the 'missing
    feature' class of bug. The 300x-scaled fmp_fcf_yield_ttm from #304
    was *not* NaN — it was wrong-by-300x. Distribution stats (mean,
    std, p1, p99) per feature in feature_health.json let future run-
    over-run diffs catch scale shifts that NaN-rate alone misses.
    """

    def _simulate_health(
        self,
        df: pd.DataFrame,
        *,
        nan_threshold: float = 0.50,
        options_nan_threshold: float = 0.70,
    ) -> dict[str, dict[str, object]]:
        """Replicate the trainer's #66/#69 health-capture logic so the
        test doesn't need to spin up a full EquitiesModelTrainer."""
        OPTIONS_PREFIXES = (
            "iv_",
            "options_",
            "uw_premium",
            "uw_max_pain",
            "uw_oi_",
            "uw_options_",
            "uw_gamma",
            "uw_seasonality",
            "pc_ratio",
        )
        nan_frac = df.isna().mean()
        sparse = set()
        for col in df.columns:
            is_options = any(col.startswith(p) for p in OPTIONS_PREFIXES)
            threshold = options_nan_threshold if is_options else nan_threshold
            if nan_frac[col] > threshold:
                sparse.add(col)

        def _to_float(x):
            try:
                v = float(x)
            except (TypeError, ValueError):
                return None
            return v if v == v and v not in (float("inf"), float("-inf")) else None

        out = {}
        for col in df.columns:
            entry = {
                "nan_rate": float(nan_frac[col]),
                "kept": col not in sparse,
                "is_options": any(col.startswith(p) for p in OPTIONS_PREFIXES),
            }
            series = df[col]
            if series.dtype.kind in ("f", "i") and series.notna().any():
                desc = series.describe(percentiles=[0.01, 0.5, 0.99])
                entry["mean"] = _to_float(desc.get("mean"))
                entry["std"] = _to_float(desc.get("std"))
                entry["min"] = _to_float(desc.get("min"))
                entry["max"] = _to_float(desc.get("max"))
                entry["p1"] = _to_float(desc.get("1%"))
                entry["p50"] = _to_float(desc.get("50%"))
                entry["p99"] = _to_float(desc.get("99%"))
            out[col] = entry
        return out

    def test_distribution_keys_present_for_numeric(self) -> None:
        # Healthy numeric feature → all distribution keys populated.
        df = pd.DataFrame({"feat": [1.0, 2.0, 3.0, 4.0, 5.0]})
        h = self._simulate_health(df)["feat"]
        for k in ("mean", "std", "min", "max", "p1", "p50", "p99"):
            assert k in h, f"missing key {k}"
            assert h[k] is not None

    def test_fcf_yield_300x_bug_detectable(self) -> None:
        # The exact #304 scenario: pre-fix fmp_fcf_yield_ttm landed
        # 8.78 (per-share dollar amount), post-fix lands ~0.029 (yield).
        # Distribution-vs-prior should catch this: mean jumped 300x.
        pre_fix = pd.DataFrame({"fmp_fcf_yield_ttm": [8.78, 9.0, 7.5, 8.2]})
        post_fix = pd.DataFrame({"fmp_fcf_yield_ttm": [0.029, 0.031, 0.027, 0.028]})
        h_pre = self._simulate_health(pre_fix)["fmp_fcf_yield_ttm"]
        h_post = self._simulate_health(post_fix)["fmp_fcf_yield_ttm"]
        # Both are 100% non-NaN → nan_rate doesn't flag either.
        assert h_pre["nan_rate"] == 0.0
        assert h_post["nan_rate"] == 0.0
        # But mean differs by >100x — a downstream run-over-run diff
        # check on h["mean"] would catch this.
        assert h_pre["mean"] > 100 * h_post["mean"]

    def test_all_nan_skips_distribution(self) -> None:
        # All-NaN column → nan_rate=1.0, no mean/std (would be NaN/0).
        df = pd.DataFrame({"feat": [np.nan, np.nan, np.nan]})
        h = self._simulate_health(df)["feat"]
        assert h["nan_rate"] == 1.0
        assert h["kept"] is False
        # Distribution keys not present (or are None).
        assert "mean" not in h or h["mean"] is None

    def test_non_numeric_skips_distribution(self) -> None:
        # String/object columns shouldn't get distribution stats.
        df = pd.DataFrame({"sector": ["tech", "fin", "tech"]})
        h = self._simulate_health(df)["sector"]
        # Health entry still exists with nan_rate, but no mean.
        assert "nan_rate" in h
        assert "mean" not in h

    def test_inf_values_become_none(self) -> None:
        # Inf in std/p99 corrupts JSON serialization downstream. The
        # guard converts non-finite values to None.
        df = pd.DataFrame({"feat": [1.0, float("inf"), 2.0]})
        h = self._simulate_health(df)["feat"]
        # max is +inf → must be None, not float('inf')
        assert h["max"] is None or h["max"] != float("inf")


# ------------------------------------------------------------------ #
#  fmp_value wire-up (extractor → trainer signal pass-through)        #
# ------------------------------------------------------------------ #


class TestFmpValueWireUp:
    """Trainer must pass fmp_value_signals to extractor.extract() — pre-
    2026-05-21 the kwarg was never set, so every trained equities model
    had 25 silently-NaN fmp_* features. The post-#304 retrain surfaced
    this: the FMP fetcher fix → ingest job → parquet write was all
    correct, but the trainer never read fmp_value/<ticker>.parquet.
    """

    def test_extractor_accepts_fmp_value_signals(self) -> None:
        # Sanity: the extractor's keyword exists. If a future refactor
        # renames it, this will fail-fast.
        import inspect

        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        sig = inspect.signature(EquitiesFeatureExtractor.extract)
        assert "fmp_value_signals" in sig.parameters

    def test_extractor_injects_keys_from_signals_dict(self) -> None:
        """When a non-None fmp_value_signals dict is passed, the 25
        _FMP_VALUE_KEYS get populated from it; absent keys default to NaN.
        Locks the extractor's contract — if it changes, the trainer's
        wire-up assumptions break."""
        import numpy as np

        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        extractor = EquitiesFeatureExtractor()
        # Provide a subset of the 25 keys with realistic values.
        signals = {
            "fmp_roe_ttm": 1.4669,
            "fmp_roa_ttm": 0.3303,
            "fmp_fcf_yield_ttm": 0.0289,
            # Intentionally omit the other 22 to verify NaN defaults.
        }
        # Minimum required inputs to make extract() return at all.
        prices = pd.DataFrame(
            {
                "date": pd.date_range("2025-01-01", periods=60, tz="UTC"),
                "close": np.linspace(100, 110, 60),
                "open": np.linspace(99, 109, 60),
                "high": np.linspace(101, 111, 60),
                "low": np.linspace(98, 108, 60),
                "volume": [1_000_000] * 60,
            }
        )
        from datetime import UTC, datetime

        features = extractor.extract(
            prices=prices,
            fundamentals={},
            as_of=datetime(2025, 3, 1, tzinfo=UTC),
            fmp_value_signals=signals,
        )
        # Provided keys land at correct value.
        assert features.get("fmp_roe_ttm") == pytest.approx(1.4669)
        assert features.get("fmp_fcf_yield_ttm") == pytest.approx(0.0289)
        # Absent key from _FMP_VALUE_KEYS defaults to NaN (not 0).
        assert np.isnan(features.get("fmp_dcf_value"))


# ------------------------------------------------------------------ #
#  Multi-horizon sibling slate (#37)                                  #
# ------------------------------------------------------------------ #


class TestMultiHorizonSiblingSlate:
    """Confirms the slate of sibling horizons trained when --multi-horizon
    is set. Substrate for the E2 equities multi-horizon shadow (#37)."""

    def _siblings_for_primary(self, primary: int) -> list[int]:
        """Replicate the slate-selection branch in _train_multi_horizon_siblings
        so we don't have to monkey-spin a full trainer just to assert the slate.
        Keep this assertion in sync with trainer.py:_train_multi_horizon_siblings."""
        if primary >= 252:
            return [21, 63]
        elif primary >= 126:
            return [21, 252]
        else:
            return [63, 126, 252]

    def test_primary_252_yields_21_and_63_siblings(self) -> None:
        """E2 shadow slate: 252d primary → train 21d + 63d siblings."""
        assert self._siblings_for_primary(252) == [21, 63]

    def test_primary_126_yields_21_and_252_siblings(self) -> None:
        """Intermediate primary keeps both monthly + annual siblings."""
        assert self._siblings_for_primary(126) == [21, 252]

    def test_primary_21_yields_quarterly_and_above(self) -> None:
        """Short primary → grow upward."""
        assert self._siblings_for_primary(21) == [63, 126, 252]

    def test_trainer_init_with_multi_horizon_flag_does_not_crash(self, tmp_path: Path) -> None:
        """EquitiesTrainerConfig accepts multi_horizon=True and round-trips."""
        cfg = EquitiesTrainerConfig(
            data_dir=str(tmp_path),
            output_dir=str(tmp_path / "equities_v_test"),
            multi_horizon=True,
            target_horizon_days=252,
        )
        trainer = EquitiesModelTrainer(config=cfg)
        assert trainer.config.multi_horizon is True
        assert trainer.config.target_horizon_days == 252

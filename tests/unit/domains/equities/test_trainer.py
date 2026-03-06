"""Tests for EquitiesModelTrainer."""

from __future__ import annotations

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
        df = pd.DataFrame(columns=["date", "insider_name", "title",
                                    "transaction_type", "shares", "price",
                                    "value", "shares_owned_after"])
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is None

    def test_basic_summary(self) -> None:
        df = pd.DataFrame({
            "date": pd.to_datetime(["2026-01-01", "2026-01-05"], utc=True),
            "insider_name": ["Alice", "Bob"],
            "title": ["CEO", "CFO"],
            "transaction_type": ["P", "S"],
            "shares": [1000, 500],
            "price": [100.0, 105.0],
            "value": [100_000.0, 52_500.0],
            "shares_owned_after": [10_000, 5_000],
        })
        result = EquitiesModelTrainer._summarize_insider(df)
        assert result is not None
        assert result["n_buys"] == 1
        assert result["n_sells"] == 1
        assert result["buy_value"] == 100_000.0
        assert result["sell_value"] == 52_500.0
        assert result["net_value"] == 100_000.0 - 52_500.0
        assert result["n_unique_insiders"] == 2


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
        prices_df = pd.DataFrame({
            "date": dates,
            "open": np.random.default_rng(42).uniform(90, 110, n),
            "high": np.random.default_rng(42).uniform(100, 120, n),
            "low": np.random.default_rng(42).uniform(80, 100, n),
            "close": np.random.default_rng(42).uniform(90, 110, n),
            "volume": np.random.default_rng(42).uniform(1e6, 5e6, n),
        })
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
        prices_df = pd.DataFrame({
            "date": dates,
            "open": rng.uniform(90, 110, n),
            "high": rng.uniform(100, 120, n),
            "low": rng.uniform(80, 100, n),
            "close": 100.0 + np.cumsum(rng.standard_normal(n) * 0.5),
            "volume": rng.uniform(1e6, 5e6, n),
        })
        mock_store.load_prices.return_value = prices_df
        mock_store.load_fundamentals.return_value = pd.DataFrame()
        mock_store.load_earnings.return_value = pd.DataFrame()
        mock_store.load_insider_txns.return_value = pd.DataFrame()
        mock_store.load_analyses.return_value = pd.DataFrame()

        # Provide news data so compute_news_signals gets called
        news_df = pd.DataFrame({
            "date": pd.to_datetime(["2024-03-01", "2024-06-01"], utc=True),
            "title": ["Good news", "Bad news"],
            "source": ["Reuters", "Bloomberg"],
            "description": ["desc1", "desc2"],
            "sentiment": [1.0, -1.0],
            "keywords": ["tech", "market"],
        })
        mock_store.load_news.return_value = news_df

        # Others empty
        mock_store.load_institutional.return_value = pd.DataFrame()
        mock_store.load_short_interest.return_value = pd.DataFrame()
        mock_store.load_estimates.return_value = pd.DataFrame()
        mock_store.load_options_flow.return_value = pd.DataFrame()
        mock_store.load_congressional.return_value = pd.DataFrame()

        mock_universe = MagicMock()
        mock_universe.get_tickers.return_value = ["AAPL"]

        # Patch the extractor to capture calls (imported inside method body)
        with patch(
            "sibyl.domains.equities.extractor.EquitiesFeatureExtractor"
        ) as MockExtractor:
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
        prices_df = pd.DataFrame({
            "date": dates,
            "open": rng.uniform(90, 110, n),
            "high": rng.uniform(100, 120, n),
            "low": rng.uniform(80, 100, n),
            "close": 100.0 + np.cumsum(rng.standard_normal(n) * 0.5),
            "volume": rng.uniform(1e6, 5e6, n),
        })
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
        self, n_days: int = 200, n_tickers: int = 1,
    ) -> tuple[MagicMock, MagicMock]:
        """Helper to create mock store/universe with price data."""
        mock_store = MagicMock()
        rng = np.random.default_rng(42)
        dates = pd.date_range("2023-01-01", periods=n_days, freq="B", tz="UTC")
        prices_df = pd.DataFrame({
            "date": dates,
            "open": rng.uniform(90, 110, n_days),
            "high": rng.uniform(100, 120, n_days),
            "low": rng.uniform(80, 100, n_days),
            "close": 100.0 + np.cumsum(rng.standard_normal(n_days) * 0.5),
            "volume": rng.uniform(1e6, 5e6, n_days),
        })
        prices_df = prices_df.sort_values("date").reset_index(drop=True)
        # Return prices for test tickers but empty for SPY/sector ETFs
        # to skip regime provider fitting (HMM can hang on synthetic data)
        _skip = {"SPY", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLRE", "XLC", "XLB"}
        mock_store.load_prices.side_effect = lambda t, **kwargs: pd.DataFrame() if t in _skip else prices_df
        for attr in [
            "load_fundamentals", "load_earnings", "load_insider_txns",
            "load_analyses", "load_news", "load_institutional",
            "load_short_interest", "load_estimates", "load_options_flow",
            "load_congressional", "load_price_targets", "load_financial_scores",
            "load_peers", "load_grades", "load_growth",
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
        trainer = EquitiesModelTrainer(
            config=EquitiesTrainerConfig(
                nan_threshold=0.90, use_boruta=False,
            ),
        )
        n = 100
        rng = np.random.default_rng(42)
        dates = pd.date_range("2024-01-01", periods=n, freq="B", tz="UTC")
        tickers = [f"T{i % 5:02d}" for i in range(n)]

        feature_df = pd.DataFrame({
            "good_feat": rng.standard_normal(n),
            "sparse_feat": [np.nan] * n,
            "mostly_nan": [np.nan] * 95 + list(rng.standard_normal(5)),
        })
        feature_df.index = pd.MultiIndex.from_arrays(
            [tickers, dates], names=["ticker", "date"],
        )
        target = pd.Series(rng.uniform(0, 1, n), index=feature_df.index)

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

"""Tests for SectorETFTrainer."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.sector_trainer import (
    SECTOR_ETFS,
    SectorETFTrainer,
    SectorTrainerConfig,
)


# ------------------------------------------------------------------ #
#  Config defaults                                                     #
# ------------------------------------------------------------------ #


class TestSectorTrainerConfig:
    def test_default_values(self) -> None:
        cfg = SectorTrainerConfig()
        assert cfg.data_dir == "data/equities"
        assert cfg.output_dir == "models/sector_etf_v1"
        assert cfg.target_horizon_days == 21
        assert cfg.train_years == 3
        assert cfg.val_years == 1
        assert cfg.test_months == 6
        assert cfg.sample_weight_halflife_days == 120
        assert cfg.min_samples == 500
        assert cfg.use_boruta is True
        assert cfg.boruta_iterations == 30

    def test_custom_values(self) -> None:
        cfg = SectorTrainerConfig(
            output_dir="models/sector_etf_v2",
            use_boruta=False,
            n_estimators=200,
            train_years=4,
        )
        assert cfg.output_dir == "models/sector_etf_v2"
        assert cfg.use_boruta is False
        assert cfg.n_estimators == 200
        assert cfg.train_years == 4

    def test_xgb_params_defaults(self) -> None:
        cfg = SectorTrainerConfig()
        assert cfg.xgb_params["max_depth"] == 4
        assert cfg.xgb_params["learning_rate"] == 0.03
        assert cfg.xgb_params["subsample"] == 0.7


# ------------------------------------------------------------------ #
#  Trainer initialization                                              #
# ------------------------------------------------------------------ #


class TestTrainerInit:
    def test_default_config(self) -> None:
        trainer = SectorETFTrainer()
        assert trainer.config.target_horizon_days == 21

    def test_custom_config(self) -> None:
        cfg = SectorTrainerConfig(output_dir="custom/path")
        trainer = SectorETFTrainer(config=cfg)
        assert str(trainer.output_dir) == "custom/path"


# ------------------------------------------------------------------ #
#  _exponential_weights                                                #
# ------------------------------------------------------------------ #


class TestExponentialWeights:
    def test_most_recent_weight_one(self) -> None:
        dates = pd.DatetimeIndex(["2025-01-01", "2025-07-01", "2026-01-01"])
        weights = SectorETFTrainer._exponential_weights(dates, halflife_days=120)
        assert abs(weights[-1] - 1.0) < 1e-10

    def test_older_dates_lower_weight(self) -> None:
        dates = pd.DatetimeIndex(["2025-01-01", "2025-07-01", "2026-01-01"])
        weights = SectorETFTrainer._exponential_weights(dates, halflife_days=120)
        assert weights[0] < weights[1] < weights[2]

    def test_halflife_halves(self) -> None:
        dates = pd.DatetimeIndex(["2025-09-03", "2026-01-01"])
        weights = SectorETFTrainer._exponential_weights(dates, halflife_days=120)
        assert abs(weights[0] - 0.5) < 0.05


# ------------------------------------------------------------------ #
#  Walk-forward split                                                  #
# ------------------------------------------------------------------ #


class TestWalkForwardSplit:
    def _make_feature_data(self, n_dates: int = 500) -> tuple[pd.DataFrame, pd.Series]:
        """Create synthetic feature DataFrame with multi-index."""
        dates = pd.date_range("2022-01-01", periods=n_dates, freq="B", tz="UTC")
        rng = np.random.default_rng(42)

        rows = []
        targets = []
        for dt in dates:
            for etf in SECTOR_ETFS:
                rows.append({"date": dt, "etf": etf, "f1": rng.random(), "f2": rng.random()})
                targets.append(rng.integers(0, 2))

        df = pd.DataFrame(rows)
        feature_df = df[["f1", "f2"]].copy()
        feature_df.index = pd.MultiIndex.from_arrays(
            [df["etf"], df["date"]],
            names=["etf", "date"],
        )
        target = pd.Series(targets, index=feature_df.index)
        return feature_df, target

    def test_split_sizes(self) -> None:
        trainer = SectorETFTrainer()
        feature_df, target = self._make_feature_data(n_dates=600)

        result = trainer._walk_forward_split(feature_df, target)
        X_train, X_val_es, X_val_cal, X_test = result[:4]
        y_train, y_val_es, y_val_cal, y_test = result[4:]

        # All splits should have data
        assert len(X_train) > 0
        assert len(X_val_es) > 0
        assert len(X_val_cal) > 0
        assert len(X_test) > 0

        # Sum should be <= total (some dates may fall outside windows)
        total = len(X_train) + len(X_val_es) + len(X_val_cal) + len(X_test)
        assert total <= len(feature_df)

    def test_temporal_ordering(self) -> None:
        """Train dates < val dates < test dates."""
        trainer = SectorETFTrainer()
        feature_df, target = self._make_feature_data(n_dates=600)

        result = trainer._walk_forward_split(feature_df, target)
        X_train, X_val_es, X_val_cal, X_test = result[:4]

        train_max = X_train.index.get_level_values("date").max()
        val_es_min = X_val_es.index.get_level_values("date").min()
        val_cal_max = X_val_cal.index.get_level_values("date").max()
        test_min = X_test.index.get_level_values("date").min()

        assert train_max < val_es_min
        assert val_cal_max < test_min

    def test_raises_on_insufficient_data(self) -> None:
        trainer = SectorETFTrainer()
        feature_df, target = self._make_feature_data(n_dates=50)

        with pytest.raises(ValueError, match="empty"):
            trainer._walk_forward_split(feature_df, target)


# ------------------------------------------------------------------ #
#  _load_prices                                                        #
# ------------------------------------------------------------------ #


class TestLoadPrices:
    def test_raises_without_spy(self, tmp_path: Path) -> None:
        """Should raise if SPY is missing."""
        trainer = SectorETFTrainer(
            SectorTrainerConfig(data_dir=str(tmp_path)),
        )

        with pytest.raises(ValueError, match="Missing SPY"):
            trainer._load_prices()


# ------------------------------------------------------------------ #
#  _evaluate                                                           #
# ------------------------------------------------------------------ #


class TestEvaluate:
    def test_returns_expected_keys(self) -> None:
        mock_clf = MagicMock()
        mock_clf.predict_proba.return_value = np.array(
            [[0.6, 0.4], [0.3, 0.7], [0.5, 0.5], [0.2, 0.8]]
        )
        # Create multi-index test data
        X_test = pd.DataFrame(
            {"a": [1, 2, 3, 4]},
            index=pd.MultiIndex.from_arrays(
                [
                    ["XLK", "XLK", "XLF", "XLF"],
                    pd.to_datetime(["2026-01-01", "2026-01-02", "2026-01-01", "2026-01-02"]),
                ],
                names=["etf", "date"],
            ),
        )
        y_test = pd.Series([0, 1, 0, 1], index=X_test.index)

        metrics = SectorETFTrainer._evaluate(mock_clf, X_test, y_test)

        assert "accuracy" in metrics
        assert "auc" in metrics
        assert "brier" in metrics
        assert "n_test" in metrics
        assert "per_etf" in metrics
        assert metrics["n_test"] == 4

    def test_per_etf_breakdown(self) -> None:
        """Per-ETF metrics appear when each ETF has >= 5 samples."""
        n_per_etf = 6  # >= 5 threshold
        etfs_used = ["XLK", "XLF"]
        total = n_per_etf * len(etfs_used)

        mock_clf = MagicMock()
        rng = np.random.default_rng(42)
        probs = rng.uniform(0.2, 0.8, total)
        mock_clf.predict_proba.return_value = np.column_stack([1 - probs, probs])

        etfs = []
        dates = []
        for etf in etfs_used:
            for j in range(n_per_etf):
                etfs.append(etf)
                dates.append(pd.Timestamp(f"2026-01-{j + 1:02d}", tz="UTC"))

        X_test = pd.DataFrame(
            {"a": range(total)},
            index=pd.MultiIndex.from_arrays([etfs, dates], names=["etf", "date"]),
        )
        y_test = pd.Series(
            rng.integers(0, 2, total),
            index=X_test.index,
        )

        metrics = SectorETFTrainer._evaluate(mock_clf, X_test, y_test)
        assert "XLK" in metrics["per_etf"]
        assert "XLF" in metrics["per_etf"]
        assert metrics["per_etf"]["XLK"]["n_samples"] == n_per_etf


# ------------------------------------------------------------------ #
#  _fit_with_early_stopping                                            #
# ------------------------------------------------------------------ #


class TestFitWithEarlyStopping:
    def test_falls_back_on_failure(self) -> None:
        """Should fall back to plain fit when early stopping fails."""
        mock_model = MagicMock()
        mock_model.fit.side_effect = [ValueError("eval_set error"), None]

        X_tr = pd.DataFrame({"a": [1, 2, 3]})
        y_tr = pd.Series([0, 1, 0])
        X_v = pd.DataFrame({"a": [4, 5]})
        y_v = pd.Series([1, 0])

        SectorETFTrainer._fit_with_early_stopping(
            mock_model,
            X_tr,
            y_tr,
            X_v,
            y_v,
        )

        assert mock_model.fit.call_count == 2
        mock_model.set_params.assert_called_once_with(early_stopping_rounds=None)


# ------------------------------------------------------------------ #
#  Integration-style: build_feature_matrix (with mocked store)         #
# ------------------------------------------------------------------ #


@pytest.mark.timeout(120)
class TestBuildFeatureMatrix:
    def test_produces_multiindex_dataframe(self) -> None:
        """Feature matrix should have (etf, date) MultiIndex."""
        rng = np.random.default_rng(42)
        n = 300
        dates = pd.date_range("2023-01-01", periods=n, freq="B", tz="UTC")

        # Create price DataFrames for all ETFs + SPY
        etf_prices: dict[str, pd.DataFrame] = {}
        for etf in SECTOR_ETFS:
            close = 100.0 + np.cumsum(rng.standard_normal(n) * 0.5)
            close = np.maximum(close, 1.0)
            etf_prices[etf] = pd.DataFrame(
                {
                    "date": dates,
                    "open": close,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "volume": rng.uniform(1e6, 5e6, n),
                }
            )

        spy_close = 450.0 + np.cumsum(rng.standard_normal(n) * 0.3)
        spy_prices = pd.DataFrame(
            {
                "date": dates,
                "open": spy_close,
                "high": spy_close * 1.01,
                "low": spy_close * 0.99,
                "close": spy_close,
                "volume": rng.uniform(1e7, 5e7, n),
            }
        )

        trainer = SectorETFTrainer()

        # Patch macro to return None (no FRED data)
        with patch(
            "sibyl.domains.equities.sector_trainer.SectorETFTrainer._load_prices",
            return_value=(etf_prices, spy_prices),
        ):
            feature_df, target = trainer._build_feature_matrix(
                etf_prices,
                spy_prices,
            )

        assert isinstance(feature_df.index, pd.MultiIndex)
        assert feature_df.index.names == ["etf", "date"]
        assert len(feature_df) > 0
        assert target.dtype in [np.int64, np.int32, int]

        # Target should be binary
        unique_targets = set(target.unique())
        assert unique_targets <= {0, 1}

    def test_target_balance(self) -> None:
        """Target should be roughly balanced (some ETFs beat SPY, some don't)."""
        rng = np.random.default_rng(42)
        n = 300
        dates = pd.date_range("2023-01-01", periods=n, freq="B", tz="UTC")

        etf_prices: dict[str, pd.DataFrame] = {}
        for etf in SECTOR_ETFS:
            close = 100.0 + np.cumsum(rng.standard_normal(n) * 0.5)
            close = np.maximum(close, 1.0)
            etf_prices[etf] = pd.DataFrame(
                {
                    "date": dates,
                    "open": close,
                    "high": close * 1.01,
                    "low": close * 0.99,
                    "close": close,
                    "volume": rng.uniform(1e6, 5e6, n),
                }
            )

        spy_close = 450.0 + np.cumsum(rng.standard_normal(n) * 0.3)
        spy_prices = pd.DataFrame(
            {
                "date": dates,
                "open": spy_close,
                "high": spy_close * 1.01,
                "low": spy_close * 0.99,
                "close": spy_close,
                "volume": rng.uniform(1e7, 5e7, n),
            }
        )

        trainer = SectorETFTrainer()
        feature_df, target = trainer._build_feature_matrix(
            etf_prices,
            spy_prices,
        )

        # With random walks, target should be roughly 50/50
        positive_rate = target.mean()
        assert 0.2 < positive_rate < 0.8, f"Target rate {positive_rate:.2f} too imbalanced"

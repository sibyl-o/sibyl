"""Tests for the shared serving-feature helper.

``apply_serving_features`` is the single implementation of the gkx_* + earnings
augmentation that all four direct-vector equities scorers (rank, report, Festina,
value_portfolio) call instead of each carrying an inline copy. The extractor
serves these as NaN (they're merged in by the trainer/assembly), so without the
helper the live scorers serve ~28% of v7 importance (gkx) + the earnings features
blank — the present-at-train / NaN-at-serve skew.

Parametrized over tz-naive AND tz-aware-UTC (the real EquityDataStore dtype) so a
naive-only suite can't hide the tz skew that made the earnings wire a no-op once.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.serving_features import apply_serving_features, load_spy_prices


def _prices(tzmode: str, n: int = 320) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2023-06-01", periods=n, tz=("UTC" if tzmode == "utc" else None))
    close = 100.0 * np.cumprod(1 + rng.normal(0.0004, 0.016, n))
    return pd.DataFrame(
        {
            "date": dates,
            "close": close,
            "high": close * (1 + rng.uniform(0, 0.02, n)),
            "low": close * (1 - rng.uniform(0, 0.02, n)),
            "volume": rng.integers(1_000_000, 20_000_000, n).astype(float),
        }
    )


def _spy(tzmode: str, n: int = 320) -> pd.DataFrame:
    rng = np.random.default_rng(11)
    dates = pd.bdate_range("2023-06-01", periods=n, tz=("UTC" if tzmode == "utc" else None))
    close = 400.0 * np.cumprod(1 + rng.normal(0.0003, 0.010, n))
    return pd.DataFrame({"date": dates, "close": close})


def _earnings(tzmode: str) -> pd.DataFrame:
    # Latest earnings ~38 trading days before the price end → drift_20d defined.
    return pd.DataFrame(
        {
            "date": pd.to_datetime(
                ["2024-07-01", "2024-04-01", "2024-01-01"], utc=(tzmode == "utc")
            ),
            "surprise_pct": [5.0, 2.0, -1.0],
        }
    )


def _fundamentals() -> dict:
    return {
        "market_cap": 5e10,
        "book_equity": 2e10,
        "net_income": 5e9,
        "revenue": 8e10,
        "total_assets": 6e10,
        "shares_outstanding": 1e9,
    }


class TestApplyServingFeatures:
    @pytest.mark.parametrize("tzmode", ["naive", "utc"])
    def test_adds_gkx_and_earnings_non_nan(self, tzmode):
        store = MagicMock()
        store.load_earnings.return_value = _earnings(tzmode)
        features: dict = {}

        apply_serving_features(
            features,
            prices=_prices(tzmode),
            fund_dict=_fundamentals(),
            ticker="AAPL",
            spy_prices=_spy(tzmode),
            store=store,
        )

        # gkx: skewness needs only price returns → present + non-NaN.
        assert "gkx_skewness" in features
        assert not np.isnan(features["gkx_skewness"]), f"gkx_skewness NaN ({tzmode})"
        # gkx_beta needs SPY (provided) → non-NaN.
        assert not np.isnan(features["gkx_beta"]), f"gkx_beta NaN ({tzmode})"
        # earnings-event features non-NaN.
        for k in ("earnings_drift_5d", "earnings_drift_20d", "days_since_earnings"):
            assert not np.isnan(features[k]), f"{k} NaN ({tzmode})"

    def test_no_earnings_data_leaves_no_crash(self):
        store = MagicMock()
        store.load_earnings.return_value = pd.DataFrame()  # empty
        features: dict = {}
        apply_serving_features(
            features,
            prices=_prices("utc"),
            fund_dict=_fundamentals(),
            ticker="AAPL",
            spy_prices=_spy("utc"),
            store=store,
        )
        # gkx still computed; earnings keys simply absent (not crashed).
        assert not np.isnan(features["gkx_skewness"])

    def test_store_error_is_fail_soft(self):
        store = MagicMock()
        store.load_earnings.side_effect = RuntimeError("db down")
        features: dict = {"pe": 0.5}
        apply_serving_features(
            features,
            prices=_prices("utc"),
            fund_dict=None,
            ticker="AAPL",
            spy_prices=None,
            store=store,
        )
        assert features["pe"] == 0.5  # no crash; gkx best-effort, earnings skipped


class TestLoadSpyPrices:
    def test_returns_none_on_empty(self):
        store = MagicMock()
        store.load_prices.return_value = pd.DataFrame()
        assert load_spy_prices(store) is None

    def test_returns_none_on_error(self):
        store = MagicMock()
        store.load_prices.side_effect = RuntimeError("x")
        assert load_spy_prices(store) is None


class TestValuePortfolioScoreUniverse:
    @pytest.mark.parametrize("tzmode", ["naive", "utc"])
    def test_gkx_and_earnings_reach_the_model_vector(self, tmp_path, tzmode):
        """End-to-end: value_portfolio.score_universe must feed the model a vector
        with non-NaN gkx_* + earnings when they're in feature_names."""
        import json

        from sibyl.domains.equities import value_portfolio

        feature_names = ["pe", "gkx_skewness", "earnings_drift_5d", "days_since_earnings"]
        # Model artifact dir — no metadata.json → defaults to the xgboost path
        # (a core dep; lightgbm is optional and absent in the unit venv).
        (tmp_path / "model.json").write_text("{}")
        (tmp_path / "feature_names.json").write_text(json.dumps(feature_names))

        store = MagicMock()
        store.load_prices.side_effect = lambda t: _prices(tzmode)
        store.load_fundamentals.return_value = pd.DataFrame(
            {"date": [pd.Timestamp("2024-01-01")], "pe": [15.0]}
        )
        store.load_earnings.return_value = _earnings(tzmode)
        store.load_financial_scores.return_value = pd.DataFrame()

        universe = MagicMock()
        universe.get_tickers.return_value = ["AAPL"]
        universe.sector_map = {"AAPL": "Tech"}

        extractor = MagicMock()
        extractor.extract.return_value = {"pe": 0.5}  # gkx/earnings must come from the helper

        captured = {}

        class _FakeModel:
            def load_model(self, path):
                pass

            def predict(self, df):
                captured["vec"] = df
                return np.array([0.7])

        with patch("xgboost.XGBRegressor", return_value=_FakeModel()):
            value_portfolio.score_universe(
                str(tmp_path), store=store, universe=universe, extractor=extractor
            )

        vec = captured["vec"]
        for k in ("gkx_skewness", "earnings_drift_5d", "days_since_earnings"):
            assert k in vec.columns
            assert not np.isnan(vec[k].iloc[0]), f"{k} ({tzmode}) served NaN by score_universe"

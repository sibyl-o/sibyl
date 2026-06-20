"""Tests for the `sibyl score-equities-v7` CLI scoring job.

Focused on the P1 batch-predict refactor: verifies that
`score_equities_v7_impl` calls `model.predict()` exactly once when the
universe has N tickers, falls back to per-ticker inference on batch
failure, and preserves ticker-to-score binding through the batch path.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest


def _universe_file(tmp_path: Path, tickers: list[str]) -> Path:
    path = tmp_path / "universe.txt"
    path.write_text("\n".join(tickers))
    return path


def _make_store_and_model(tickers: list[str], feature_names: list[str]):
    """Build mocked store + extractor + model triple that all succeed."""
    store = MagicMock()
    # Every ticker has enough price history and some fundamentals.
    prices_df = pd.DataFrame(
        {"date": pd.date_range("2025-01-01", periods=120), "close": [100.0] * 120}
    )
    fundamentals_df = pd.DataFrame({"date": [pd.Timestamp("2025-01-01")], "pe": [15.0]})
    store.load_prices.return_value = prices_df
    store.load_fundamentals.return_value = fundamentals_df

    extractor = MagicMock()
    extractor.extract.return_value = {fn: 0.5 for fn in feature_names}

    model = MagicMock()
    model.feature_names = feature_names

    return store, extractor, model


class TestBatchPredict:
    def test_predict_called_once_for_full_universe(self, tmp_path):
        from sibyl.cli.equities_cli import score_equities_v7_impl

        tickers = ["AAPL", "MSFT", "GOOG", "XOM", "F"]
        feature_names = ["pe", "roic", "momentum_252d"]
        store, extractor, model = _make_store_and_model(tickers, feature_names)
        # Batch predict returns one prediction per row; ordering preserved.
        model.predict.return_value = np.array([1.0, 0.5, 0.0, -0.5, -1.0])

        out = tmp_path / "preds.json"
        with (
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch(
                "sibyl.domains.equities.extractor.EquitiesFeatureExtractor",
                return_value=extractor,
            ),
            patch(
                "sibyl.domains.equities.model.EquitiesPredictionModel",
                return_value=model,
            ),
        ):
            score_equities_v7_impl(
                universe_file=str(_universe_file(tmp_path, tickers)),
                out=str(out),
                model_dir="models/equities_v7",
                data_dir=str(tmp_path),
                min_price_history=30,
            )

        # Defensive: confirm the patches actually intercepted the function's
        # local `from ... import` calls. If these fail, the patches are
        # targeting the wrong path and the rest of the test is meaningless.
        assert store.load_prices.called, "EquityDataStore mock was not used"
        assert extractor.extract.called, "EquitiesFeatureExtractor mock was not used"
        assert model.load.called, "EquitiesPredictionModel.load was not called"

        # Batch predict: exactly one call with a 5-row DataFrame.
        assert model.predict.call_count == 1
        arg = model.predict.call_args[0][0]
        assert isinstance(arg, pd.DataFrame)
        assert len(arg) == 5
        assert list(arg.columns) == feature_names

        # Artifact reflects the ticker → prediction binding.
        import json

        artifact = json.loads(out.read_text())
        assert artifact["source"] == "equities_v7"
        assert artifact["scores"]["AAPL"] == pytest.approx(1.0)
        assert artifact["scores"]["F"] == pytest.approx(-1.0)

    def test_batch_failure_falls_back_to_per_ticker(self, tmp_path, caplog):
        import logging

        from sibyl.cli.equities_cli import score_equities_v7_impl

        tickers = ["AAPL", "MSFT"]
        feature_names = ["pe"]
        store, extractor, model = _make_store_and_model(tickers, feature_names)
        # Batch raises; per-ticker succeeds.
        call_count = {"n": 0}

        def fake_predict(df):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise TypeError("batch not supported in this mock")
            # Per-ticker calls return a 1-element array.
            return np.array([0.25])

        model.predict.side_effect = fake_predict

        out = tmp_path / "preds.json"
        with (
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch(
                "sibyl.domains.equities.extractor.EquitiesFeatureExtractor",
                return_value=extractor,
            ),
            patch(
                "sibyl.domains.equities.model.EquitiesPredictionModel",
                return_value=model,
            ),
            caplog.at_level(logging.WARNING),
        ):
            score_equities_v7_impl(
                universe_file=str(_universe_file(tmp_path, tickers)),
                out=str(out),
                model_dir="models/equities_v7",
                data_dir=str(tmp_path),
                min_price_history=30,
            )

        # 1 batch call + 2 per-ticker calls = 3 total.
        assert model.predict.call_count == 3
        assert any("Batch predict failed" in rec.message for rec in caplog.records)

        import json

        artifact = json.loads(out.read_text())
        assert set(artifact["scores"]) == {"AAPL", "MSFT"}

    def test_gkx_features_populated_in_batch(self, tmp_path):
        """Regression: the production scorer must compute gkx_* itself.

        score_equities_v7_impl builds feature vectors directly (not via
        model._extract_features), so it needs its own compute_gkx_features
        call. Before that wiring, every gkx_* column in the batch was NaN —
        ~28% of v7 importance served blank to Festina. Pin that the batch
        DataFrame now carries non-NaN gkx_* values when they're in
        feature_names.
        """
        from sibyl.cli.equities_cli import score_equities_v7_impl

        tickers = ["AAPL"]
        # Mix a gkx_ feature in with ordinary ones.
        feature_names = ["pe", "gkx_skewness", "gkx_beta"]
        store, extractor, model = _make_store_and_model(tickers, feature_names)
        # Real-ish price history so FirmCharacteristicsCalculator computes
        # (needs >5 close + high/low; >price floor). 300 rising bdays.
        import numpy as np

        rng = np.random.default_rng(7)
        dates = pd.bdate_range("2023-01-02", periods=300)
        # Noisy returns so volatility/skewness are well-defined (a constant
        # drift gives zero variance → skewness NaN).
        close = 100.0 * np.cumprod(1 + rng.normal(0.0004, 0.016, 300))
        full_prices = pd.DataFrame(
            {
                "date": dates,
                "close": close,
                "high": close * (1 + rng.uniform(0, 0.02, 300)),
                "low": close * (1 - rng.uniform(0, 0.02, 300)),
                "volume": rng.integers(1_000_000, 20_000_000, 300).astype(float),
            }
        )

        def fake_load(ticker):
            # SPY and the ticker both return the same liquid history.
            return full_prices

        store.load_prices.side_effect = fake_load
        # extractor returns only the non-gkx feature; gkx must come from the
        # scorer's own compute_gkx_features call.
        extractor.extract.return_value = {"pe": 0.5}
        model.predict.return_value = np.array([0.7])

        out = tmp_path / "preds.json"
        with (
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch(
                "sibyl.domains.equities.extractor.EquitiesFeatureExtractor",
                return_value=extractor,
            ),
            patch(
                "sibyl.domains.equities.model.EquitiesPredictionModel",
                return_value=model,
            ),
        ):
            score_equities_v7_impl(
                universe_file=str(_universe_file(tmp_path, tickers)),
                out=str(out),
                model_dir="models/equities_v7",
                data_dir=str(tmp_path),
                min_price_history=30,
            )

        batch_df = model.predict.call_args[0][0]
        # gkx_skewness needs no SPY; must be present + non-NaN.
        assert "gkx_skewness" in batch_df.columns
        assert not np.isnan(batch_df["gkx_skewness"].iloc[0]), (
            "gkx_skewness must be computed by the scorer, not served as NaN"
        )
        # gkx_beta needs SPY (provided via fake_load) → also non-NaN.
        assert not np.isnan(batch_df["gkx_beta"].iloc[0]), (
            "gkx_beta should compute when SPY history is provided"
        )

    def test_thin_history_tickers_excluded_from_batch(self, tmp_path):
        from sibyl.cli.equities_cli import score_equities_v7_impl

        tickers = ["AAPL", "MSFT", "NEW"]
        feature_names = ["pe"]
        store, extractor, model = _make_store_and_model(tickers, feature_names)

        # NEW has only 5 price rows — should be excluded from the batch entirely.
        thin_prices = pd.DataFrame(
            {"date": pd.date_range("2025-01-01", periods=5), "close": [100.0] * 5}
        )
        full_prices = pd.DataFrame(
            {"date": pd.date_range("2025-01-01", periods=120), "close": [100.0] * 120}
        )

        def fake_load(ticker):
            return thin_prices if ticker == "NEW" else full_prices

        store.load_prices.side_effect = fake_load
        model.predict.return_value = np.array([0.8, 0.3])  # only 2 rows expected

        out = tmp_path / "preds.json"
        with (
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch(
                "sibyl.domains.equities.extractor.EquitiesFeatureExtractor",
                return_value=extractor,
            ),
            patch(
                "sibyl.domains.equities.model.EquitiesPredictionModel",
                return_value=model,
            ),
        ):
            score_equities_v7_impl(
                universe_file=str(_universe_file(tmp_path, tickers)),
                out=str(out),
                model_dir="models/equities_v7",
                data_dir=str(tmp_path),
                min_price_history=30,
            )

        # Batch contains only AAPL + MSFT; NEW excluded by thin-history guard.
        batch_df = model.predict.call_args[0][0]
        assert len(batch_df) == 2

        import json

        artifact = json.loads(out.read_text())
        assert set(artifact["scores"]) == {"AAPL", "MSFT"}
        assert "NEW" not in artifact["scores"]

    def test_uncertainty_map_emitted(self, tmp_path):
        """The artifact carries a per-name `uncertainty` map (EWMA realized vol).

        Wires the previously-dark Festina uncertainty column: the scorer now
        emits a width for every scored name from the same PIT close panel. Keys
        are a subset of `scores`, values are finite and non-negative, and a
        genuinely volatile name gets a strictly-positive width.
        """
        from sibyl.cli.equities_cli import score_equities_v7_impl

        tickers = ["AAPL", "MSFT"]
        feature_names = ["pe"]
        store, extractor, model = _make_store_and_model(tickers, feature_names)

        rng = np.random.default_rng(11)
        dates = pd.bdate_range("2023-01-02", periods=300)
        close = 100.0 * np.cumprod(1 + rng.normal(0.0, 0.02, 300))
        noisy_prices = pd.DataFrame({"date": dates, "close": close})
        store.load_prices.side_effect = lambda ticker: noisy_prices
        model.predict.return_value = np.array([0.6, -0.6])

        out = tmp_path / "preds.json"
        with (
            patch("sibyl.domains.equities.data.store.EquityDataStore", return_value=store),
            patch(
                "sibyl.domains.equities.extractor.EquitiesFeatureExtractor",
                return_value=extractor,
            ),
            patch(
                "sibyl.domains.equities.model.EquitiesPredictionModel",
                return_value=model,
            ),
        ):
            score_equities_v7_impl(
                universe_file=str(_universe_file(tmp_path, tickers)),
                out=str(out),
                model_dir="models/equities_v7",
                data_dir=str(tmp_path),
                min_price_history=30,
            )

        import json

        artifact = json.loads(out.read_text())
        unc = artifact["uncertainty"]
        assert set(unc) <= set(artifact["scores"])
        assert set(unc) == {"AAPL", "MSFT"}
        assert all(isinstance(v, float) and v >= 0.0 for v in unc.values())
        # ~32% annualized noise ⇒ a clearly positive width.
        assert unc["AAPL"] > 0.0

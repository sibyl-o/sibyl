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
    fundamentals_df = pd.DataFrame(
        {"date": [pd.Timestamp("2025-01-01")], "pe": [15.0]}
    )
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

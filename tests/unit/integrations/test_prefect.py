"""Tests for Prefect workflow integration.

Uses mocking since Prefect is an optional dependency. The key insight is that
_get_decorators() returns Prefect's @task/@flow decorators — we mock them with
pass-through wrappers that just call the inner function directly.

The fetch task functions use deferred imports (inside function bodies), so we
patch at the SOURCE module level (e.g. sibyl.domains.crypto.data.fetcher),
not at the consumer module.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── Mock Prefect decorators ────────────────────────────


def _make_mock_decorators():
    """Create mock @task and @flow decorators that just pass through."""

    def mock_task(**kwargs):
        """Mock @task decorator — wraps function with a fake .submit()."""

        def decorator(fn):
            fn.submit = lambda *a, **kw: SimpleNamespace(result=lambda: fn(*a, **kw))
            return fn

        return decorator

    def mock_flow(**kwargs):
        def decorator(fn):
            return fn

        return decorator

    return mock_task, mock_flow


# ── Tests ──────────────────────────────────────────────


class TestFetchTasks:
    """Test individual fetch task functions."""

    def test_fetch_ohlcv_task(self, tmp_path):
        """OHLCV fetch task should call fetcher and store."""
        from sibyl.integrations.prefect_flows import _fetch_ohlcv_task

        mock_bars = [MagicMock() for _ in range(100)]

        with (
            patch(
                "sibyl.domains.crypto.data.fetcher.CryptoDataFetcher"
            ) as MockFetcher,
            patch("sibyl.domains.crypto.data.store.CryptoDataStore") as MockStore,
        ):
            fetcher_instance = AsyncMock()
            fetcher_instance.fetch_klines = AsyncMock(return_value=mock_bars)
            fetcher_instance.close = AsyncMock()
            MockFetcher.return_value = fetcher_instance

            store_instance = MagicMock()
            store_instance.save.return_value = 100
            MockStore.return_value = store_instance

            result = _fetch_ohlcv_task(
                ["BTC"],
                str(tmp_path),
                datetime(2023, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 1, tzinfo=UTC),
            )

        assert result["BTC_ohlcv"] == 100

    def test_fetch_derivatives_task(self, tmp_path):
        """Derivatives fetch task should get funding rates and OI."""
        from sibyl.integrations.prefect_flows import _fetch_derivatives_task

        with (
            patch(
                "sibyl.domains.crypto.data.derivatives_fetcher.DerivativesFetcher"
            ) as MockFetcher,
            patch("sibyl.domains.crypto.data.store.CryptoDataStore") as MockStore,
        ):
            fetcher_instance = AsyncMock()
            fetcher_instance.fetch_funding_rates = AsyncMock(return_value=[])
            fetcher_instance.fetch_open_interest = AsyncMock(return_value=[])
            MockFetcher.return_value = fetcher_instance

            store_instance = MagicMock()
            store_instance.save_funding_rates.return_value = 50
            store_instance.save_open_interest.return_value = 30
            MockStore.return_value = store_instance

            result = _fetch_derivatives_task(
                ["BTC"],
                str(tmp_path),
                datetime(2023, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 1, tzinfo=UTC),
            )

        assert result["BTC_funding"] == 50
        assert result["BTC_oi"] == 30

    def test_fetch_fear_greed_task(self, tmp_path):
        """Fear & Greed fetch task should return count."""
        from sibyl.integrations.prefect_flows import _fetch_fear_greed_task

        with (
            patch(
                "sibyl.domains.crypto.data.fear_greed_fetcher.FearGreedFetcher"
            ) as MockFetcher,
            patch("sibyl.domains.crypto.data.store.CryptoDataStore") as MockStore,
        ):
            fetcher_instance = AsyncMock()
            fetcher_instance.fetch = AsyncMock(return_value=[])
            fetcher_instance.close = AsyncMock()
            MockFetcher.return_value = fetcher_instance

            store_instance = MagicMock()
            store_instance.save_fear_greed.return_value = 365
            MockStore.return_value = store_instance

            result = _fetch_fear_greed_task(str(tmp_path))

        assert result["fear_greed"] == 365

    def test_fetch_iv_task(self, tmp_path):
        """IV fetch task should fetch and store historical vol."""
        from sibyl.integrations.prefect_flows import _fetch_iv_task

        with (
            patch(
                "sibyl.domains.crypto.data.iv_fetcher.IVFetcher"
            ) as MockFetcher,
            patch("sibyl.domains.crypto.data.store.CryptoDataStore") as MockStore,
        ):
            fetcher_instance = AsyncMock()
            fetcher_instance.fetch_historical_vol = AsyncMock(return_value=[])
            MockFetcher.return_value = fetcher_instance

            store_instance = MagicMock()
            store_instance.save_iv.return_value = 200
            MockStore.return_value = store_instance

            result = _fetch_iv_task(["BTC"], str(tmp_path))

        assert result["BTC_iv"] == 200

    def test_fetch_macro_task(self, tmp_path):
        """Macro fetch task should fetch FRED data."""
        from sibyl.integrations.prefect_flows import _fetch_macro_task

        with (
            patch(
                "sibyl.domains.crypto.data.macro_fetcher.MacroFetcher"
            ) as MockFetcher,
            patch("sibyl.domains.crypto.data.store.CryptoDataStore") as MockStore,
        ):
            fetcher_instance = AsyncMock()
            fetcher_instance.fetch_all = AsyncMock(
                return_value={"VIXCLS": [], "DFF": []}
            )
            MockFetcher.return_value = fetcher_instance

            store_instance = MagicMock()
            store_instance.save_macro.return_value = 100
            MockStore.return_value = store_instance

            result = _fetch_macro_task(
                str(tmp_path),
                datetime(2023, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 1, tzinfo=UTC),
            )

        assert result["macro_VIXCLS"] == 100
        assert result["macro_DFF"] == 100


class TestCryptoDataFlow:
    """Test the crypto_data_flow orchestration."""

    def test_data_flow_aggregates_results(self):
        """Data flow should aggregate all task results."""
        mock_task, mock_flow = _make_mock_decorators()

        with patch(
            "sibyl.integrations.prefect_flows._get_decorators",
            return_value=(mock_task, mock_flow),
        ):
            # Patch all the individual task functions
            with (
                patch(
                    "sibyl.integrations.prefect_flows._fetch_ohlcv_task",
                    return_value={"BTC_ohlcv": 100},
                ) as mock_ohlcv,
                patch(
                    "sibyl.integrations.prefect_flows._fetch_derivatives_task",
                    return_value={"BTC_funding": 50},
                ) as mock_deriv,
                patch(
                    "sibyl.integrations.prefect_flows._fetch_iv_task",
                    return_value={"BTC_iv": 200},
                ) as mock_iv,
                patch(
                    "sibyl.integrations.prefect_flows._fetch_macro_task",
                    return_value={"macro_VIXCLS": 100},
                ) as mock_macro,
                patch(
                    "sibyl.integrations.prefect_flows._fetch_fear_greed_task",
                    return_value={"fear_greed": 365},
                ) as mock_fg,
            ):
                # Add .submit to the mocked functions
                for m in (mock_ohlcv, mock_deriv, mock_iv, mock_macro, mock_fg):
                    m.submit = lambda *a, _m=m, **kw: SimpleNamespace(
                        result=lambda: _m(*a, **kw)
                    )

                from sibyl.integrations.prefect_flows import crypto_data_flow

                result = crypto_data_flow(assets=["BTC"], start="2023-01-01")

        assert result["BTC_ohlcv"] == 100
        assert result["BTC_funding"] == 50
        assert result["BTC_iv"] == 200
        assert result["macro_VIXCLS"] == 100
        assert result["fear_greed"] == 365


class TestCryptoTrainFlow:
    """Test the crypto_train_flow orchestration."""

    def test_train_flow_calls_trainer(self):
        """Train flow should call data flow then trainer."""
        mock_task, mock_flow = _make_mock_decorators()

        with (
            patch(
                "sibyl.integrations.prefect_flows._get_decorators",
                return_value=(mock_task, mock_flow),
            ),
            patch(
                "sibyl.integrations.prefect_flows.crypto_data_flow",
                return_value={"BTC_ohlcv": 100},
            ),
            patch(
                "sibyl.domains.crypto.trainer.CryptoModelTrainer"
            ) as MockTrainer,
        ):
            trainer_instance = MagicMock()
            trainer_instance.train.return_value = {"accuracy": 0.8, "auc": 0.88}
            MockTrainer.return_value = trainer_instance

            from sibyl.integrations.prefect_flows import crypto_train_flow

            result = crypto_train_flow(
                val_year=2025,
                output="models/test",
                data_dir="data/test",
            )

        assert result["accuracy"] == 0.8
        trainer_instance.train.assert_called_once()


class TestCryptoDailyFlow:
    """Test the crypto_daily_flow orchestration."""

    def test_daily_flow_skips_retrain_when_fresh(self, tmp_path):
        """Daily flow should not retrain when model is fresh."""
        mock_task, mock_flow = _make_mock_decorators()

        # Create a fresh model file
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "model.json").write_text("{}")
        (model_dir / "metrics.json").write_text(json.dumps({"val_year": 2025}))

        with (
            patch(
                "sibyl.integrations.prefect_flows._get_decorators",
                return_value=(mock_task, mock_flow),
            ),
            patch(
                "sibyl.integrations.prefect_flows.crypto_data_flow",
                return_value={"BTC_ohlcv": 100},
            ),
        ):
            from sibyl.integrations.prefect_flows import crypto_daily_flow

            result = crypto_daily_flow(
                data_dir=str(tmp_path / "data"),
                model_dir=str(model_dir),
                staleness_days=7,
            )

        assert result["retrained"] is False

    def test_daily_flow_retrains_when_stale(self, tmp_path):
        """Daily flow should retrain when model is stale."""
        mock_task, mock_flow = _make_mock_decorators()

        # Create a stale model file (old val_year)
        model_dir = tmp_path / "model"
        model_dir.mkdir()
        (model_dir / "model.json").write_text("{}")
        (model_dir / "metrics.json").write_text(json.dumps({"val_year": 2020}))

        with (
            patch(
                "sibyl.integrations.prefect_flows._get_decorators",
                return_value=(mock_task, mock_flow),
            ),
            patch(
                "sibyl.integrations.prefect_flows.crypto_data_flow",
                return_value={"BTC_ohlcv": 100},
            ),
            patch(
                "sibyl.domains.crypto.trainer.CryptoModelTrainer"
            ) as MockTrainer,
        ):
            trainer_instance = MagicMock()
            trainer_instance.train.return_value = {"accuracy": 0.8}
            MockTrainer.return_value = trainer_instance

            from sibyl.integrations.prefect_flows import crypto_daily_flow

            result = crypto_daily_flow(
                data_dir=str(tmp_path / "data"),
                model_dir=str(model_dir),
                staleness_days=7,
            )

        assert result["retrained"] is True
        assert result["metrics"]["accuracy"] == 0.8

    def test_daily_flow_retrains_when_no_model(self, tmp_path):
        """Daily flow should retrain when no model exists."""
        mock_task, mock_flow = _make_mock_decorators()

        model_dir = tmp_path / "no_model"

        with (
            patch(
                "sibyl.integrations.prefect_flows._get_decorators",
                return_value=(mock_task, mock_flow),
            ),
            patch(
                "sibyl.integrations.prefect_flows.crypto_data_flow",
                return_value={"BTC_ohlcv": 100},
            ),
            patch(
                "sibyl.domains.crypto.trainer.CryptoModelTrainer"
            ) as MockTrainer,
        ):
            trainer_instance = MagicMock()
            trainer_instance.train.return_value = {"accuracy": 0.79}
            MockTrainer.return_value = trainer_instance

            from sibyl.integrations.prefect_flows import crypto_daily_flow

            result = crypto_daily_flow(
                data_dir=str(tmp_path / "data"),
                model_dir=str(model_dir),
                staleness_days=7,
            )

        assert result["retrained"] is True


class TestHasPrefect:
    """Test Prefect availability detection."""

    def test_has_prefect_returns_bool(self):
        from sibyl.integrations import has_prefect

        result = has_prefect()
        assert isinstance(result, bool)

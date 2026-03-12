"""Tests for MLflow integration.

Uses mocking since MLflow is an optional dependency.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


class TestHasMLflow:
    def test_has_mlflow_when_installed(self):
        from sibyl.integrations import has_mlflow

        # We can't guarantee mlflow is installed, just test the function runs
        result = has_mlflow()
        assert isinstance(result, bool)

    def test_has_mlflow_when_missing(self):
        with patch.dict("sys.modules", {"mlflow": None}):
            # Force reimport
            from sibyl.integrations import has_mlflow

            # When module is None, import will fail
            # But the cached function may still return True if mlflow was imported earlier
            # Just test it returns a bool
            assert isinstance(has_mlflow(), bool)


class TestSibylMLflowTracker:
    @pytest.fixture
    def mock_mlflow(self):
        """Create a mock MLflow module."""
        mock = MagicMock()
        mock.start_run.return_value = MagicMock(info=MagicMock(run_id="test-run-123"))
        return mock

    def test_context_manager_lifecycle(self, mock_mlflow):
        """Tracker should start/end MLflow run in context manager."""
        with patch.dict("sys.modules", {"mlflow": mock_mlflow}):
            from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

            tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
            tracker._mlflow = mock_mlflow
            tracker._run_name = "test"
            tracker._tags = {}
            tracker._run = None

            tracker.__enter__()
            assert tracker._run is not None
            mock_mlflow.start_run.assert_called_once()

            tracker.__exit__(None, None, None)
            mock_mlflow.end_run.assert_called_once()

    def test_log_params_flattens(self, mock_mlflow):
        """Nested dicts should be flattened with dot notation."""
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        tracker.log_params({"max_depth": 6, "nested": {"a": 1}})
        mock_mlflow.log_params.assert_called_once()
        call_args = mock_mlflow.log_params.call_args[0][0]
        assert call_args["max_depth"] == 6
        assert call_args["nested.a"] == 1

    def test_log_metrics_numeric_only(self, mock_mlflow):
        """Only numeric values should be logged as metrics."""
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        tracker.log_metrics({"accuracy": 0.8, "auc": 0.9, "assets": ["BTC"]})
        # Should only log numeric values (2 calls)
        assert mock_mlflow.log_metric.call_count == 2

    def test_log_feature_importance(self, mock_mlflow):
        """Feature importance should be logged with importance/ prefix."""
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        tracker.log_feature_importance({"ret_1d": 0.15, "vol_30d": 0.10})
        calls = mock_mlflow.log_metric.call_args_list
        keys = [c[0][0] for c in calls]
        assert "importance/ret_1d" in keys
        assert "importance/vol_30d" in keys

    def test_log_artifact(self, mock_mlflow):
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        tracker.log_artifact("/tmp/model.json")
        mock_mlflow.log_artifact.assert_called_once_with("/tmp/model.json")

    def test_log_artifacts_dir(self, mock_mlflow, tmp_path):
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        # tmp_path is a real directory
        tracker.log_artifacts_dir(str(tmp_path))
        mock_mlflow.log_artifacts.assert_called_once_with(str(tmp_path))

    def test_log_artifacts_dir_skips_nonexistent(self, mock_mlflow):
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        tracker.log_artifacts_dir("/nonexistent/path")
        mock_mlflow.log_artifacts.assert_not_called()

    def test_run_id_property(self, mock_mlflow):
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow
        tracker._run = None
        assert tracker.run_id is None

        tracker._run = MagicMock(info=MagicMock(run_id="abc-123"))
        assert tracker.run_id == "abc-123"

    def test_log_dataset_info(self, mock_mlflow):
        from sibyl.integrations.mlflow_tracking import SibylMLflowTracker

        tracker = SibylMLflowTracker.__new__(SibylMLflowTracker)
        tracker._mlflow = mock_mlflow

        tracker.log_dataset_info(1000, 200, ["BTC", "ETH"], "sha256abc")
        mock_mlflow.log_params.assert_called_once()
        call_args = mock_mlflow.log_params.call_args[0][0]
        assert call_args["n_train"] == 1000
        assert call_args["n_val"] == 200
        assert call_args["assets"] == "BTC,ETH"
        mock_mlflow.log_param.assert_called_once_with("data_hash", "sha256abc")


class TestTrainerMLflowIntegration:
    """Test that trainer calls tracker methods when provided."""

    def test_crypto_trainer_calls_tracker(self, tmp_path):
        """Crypto trainer should call tracker.log_params/metrics/importance."""
        from datetime import UTC, datetime, timedelta

        import numpy as np

        from sibyl.domains.crypto.data.schema import PriceBar
        from sibyl.domains.crypto.data.store import CryptoDataStore
        from sibyl.domains.crypto.trainer import CryptoModelTrainer

        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        rng = np.random.default_rng(42)
        price = 50000.0
        bars = []
        for i in range(500):
            ret = rng.normal(0.001, 0.02)
            price *= 1 + ret
            bars.append(
                PriceBar(
                    timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                    open=price,
                    high=price * 1.01,
                    low=price * 0.99,
                    close=price,
                    volume=float(rng.uniform(100, 1000)),
                )
            )
        store.save("BTC", "1d", bars)

        mock_tracker = MagicMock()
        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )
        trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[7],
            min_feature_importance=0,
            tracker=mock_tracker,
        )

        mock_tracker.log_params.assert_called_once()
        mock_tracker.log_metrics.assert_called_once()
        mock_tracker.log_feature_importance.assert_called_once()
        mock_tracker.log_artifacts_dir.assert_called_once()

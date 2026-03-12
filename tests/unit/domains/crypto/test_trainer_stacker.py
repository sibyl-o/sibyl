"""Tests for Dirichlet stacker integration in CryptoModelTrainer."""

from __future__ import annotations

import inspect
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import numpy as np
import pytest

from sibyl.domains.crypto.data.schema import PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.trainer import CryptoModelTrainer
from sibyl.learning.dirichlet_stacker import DirichletStacker


def _generate_price_data(
    n: int = 500,
    start_price: float = 50000.0,
) -> list[PriceBar]:
    """Generate synthetic daily BTC price bars."""
    rng = np.random.default_rng(42)
    bars = []
    price = start_price
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        bars.append(
            PriceBar(
                timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
                open=price * (1 + rng.normal(0, 0.003)),
                high=price * (1 + abs(rng.normal(0, 0.01))),
                low=price * (1 - abs(rng.normal(0, 0.01))),
                close=price,
                volume=float(rng.uniform(100, 1000)),
            )
        )
    return bars


class TestComputeBSValidationProbs:
    """Tests for _compute_bs_validation_probs method."""

    def test_returns_array(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        import pandas as pd

        val_df = pd.DataFrame(
            {
                "spot": [50000.0, 60000.0, 40000.0],
                "strike": [55000, 55000, 45000],
                "expiry_days": [7, 7, 3],
            }
        )
        result = trainer._compute_bs_validation_probs(val_df)
        assert isinstance(result, np.ndarray)
        assert len(result) == 3

    def test_probs_in_valid_range(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        import pandas as pd

        val_df = pd.DataFrame(
            {
                "spot": [50000.0, 100000.0, 30000.0, 50000.0],
                "strike": [55000, 90000, 35000, 50000],
                "expiry_days": [7, 14, 1, 30],
            }
        )
        result = trainer._compute_bs_validation_probs(val_df)
        assert all(0.01 <= p <= 0.99 for p in result)

    def test_invalid_spot_returns_half(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        import pandas as pd

        val_df = pd.DataFrame(
            {
                "spot": [0.0, -100.0],
                "strike": [50000, 50000],
                "expiry_days": [7, 7],
            }
        )
        result = trainer._compute_bs_validation_probs(val_df)
        assert all(p == 0.5 for p in result)


class TestFitDirichletStacker:
    """Tests for _fit_dirichlet_stacker method."""

    def test_returns_stacker(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        rng = np.random.default_rng(42)
        ml_probs = rng.random(100)
        bs_probs = rng.random(100)
        labels = (ml_probs > 0.5).astype(int)

        stacker = trainer._fit_dirichlet_stacker(ml_probs, bs_probs, labels)
        assert isinstance(stacker, DirichletStacker)
        assert stacker.fitted

    def test_returns_none_on_failure(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        # Empty arrays trigger ValueError in fit
        stacker = trainer._fit_dirichlet_stacker(
            np.array([]),
            np.array([]),
            np.array([]),
        )
        assert stacker is None

    def test_weights_non_uniform(self, tmp_path):
        """When ML is clearly better, stacker should favor ML."""
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        # ML is always right, BS always at 0.5
        ml_probs = np.array([0.9] * 50 + [0.1] * 50)
        bs_probs = np.array([0.5] * 100)
        labels = np.array([1] * 50 + [0] * 50)

        stacker = trainer._fit_dirichlet_stacker(ml_probs, bs_probs, labels)
        assert stacker is not None
        w = stacker.weights()
        assert w["ml"] > w["bs"]


class TestSaveModelStacker:
    """Tests for Dirichlet stacker persistence in _save_model."""

    def test_writes_dirichlet_stacker_json(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        mock_model = MagicMock()
        mock_model.save_model = MagicMock()

        stacker = DirichletStacker(expert_names=["ml", "bs"])
        stacker.fit({"ml": [0.8, 0.2], "bs": [0.5, 0.5]}, [1, 0])

        trainer._save_model(
            model=mock_model,
            feature_names=["f1", "f2"],
            metrics={"accuracy": 0.8},
            dirichlet_stacker=stacker,
        )

        stacker_path = tmp_path / "model" / "dirichlet_stacker.json"
        assert stacker_path.exists()
        data = json.loads(stacker_path.read_text())
        assert "alphas" in data
        assert "expert_names" in data

    def test_skips_when_none(self, tmp_path):
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "model"),
        )
        mock_model = MagicMock()
        mock_model.save_model = MagicMock()

        trainer._save_model(
            model=mock_model,
            feature_names=["f1", "f2"],
            metrics={"accuracy": 0.8},
            dirichlet_stacker=None,
        )

        stacker_path = tmp_path / "model" / "dirichlet_stacker.json"
        assert not stacker_path.exists()

    def test_save_model_accepts_param(self):
        sig = inspect.signature(CryptoModelTrainer._save_model)
        assert "dirichlet_stacker" in sig.parameters


@pytest.mark.slow
class TestTrainSavesStacker:
    """Integration: full train() saves dirichlet_stacker.json."""

    def test_full_train_saves_stacker(self, tmp_path):
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],
            expiry_days=[3, 7],
        )

        stacker_path = output_dir / "dirichlet_stacker.json"
        assert stacker_path.exists()

        # Verify it's loadable
        loaded = DirichletStacker.load(stacker_path)
        assert loaded.fitted
        w = loaded.weights()
        assert abs(w["ml"] + w["bs"] - 1.0) < 1e-10

        # Metrics should still be returned
        assert "accuracy" in metrics
        assert "auc" in metrics

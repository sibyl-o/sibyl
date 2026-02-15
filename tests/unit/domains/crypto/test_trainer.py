"""Tests for crypto model trainer."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pytest

from sibyl.domains.crypto.data.schema import PriceBar
from sibyl.domains.crypto.data.store import CryptoDataStore
from sibyl.domains.crypto.trainer import CryptoModelTrainer


def _generate_price_data(
    n: int = 500, start_price: float = 50000.0,
) -> list[PriceBar]:
    """Generate synthetic daily BTC price bars."""
    rng = np.random.default_rng(42)
    bars = []
    price = start_price
    for i in range(n):
        ret = rng.normal(0.001, 0.02)
        price *= 1 + ret
        bars.append(PriceBar(
            timestamp=datetime(2023, 1, 1, tzinfo=UTC) + timedelta(days=i),
            open=price * (1 + rng.normal(0, 0.003)),
            high=price * (1 + abs(rng.normal(0, 0.01))),
            low=price * (1 - abs(rng.normal(0, 0.01))),
            close=price,
            volume=float(rng.uniform(100, 1000)),
        ))
    return bars


class TestTrainer:
    def test_train_produces_metrics(self, tmp_path):
        """Train on synthetic data and verify metrics are returned."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        # Generate 500 days of BTC data (2023-01 through 2024-06+)
        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
        )

        metrics = trainer.train(
            assets=["BTC"],
            val_year=2024,
            strike_pcts=[0.95, 1.05],  # Reduced grid for speed
            expiry_days=[3, 7],
        )

        assert "accuracy" in metrics
        assert "auc" in metrics
        assert "brier" in metrics
        assert "n_train" in metrics
        assert "n_val" in metrics
        assert metrics["n_train"] > 0
        assert metrics["n_val"] > 0
        assert 0.0 < metrics["accuracy"] < 1.0
        assert 0.0 < metrics["auc"] < 1.0

    def test_model_files_saved(self, tmp_path):
        """Verify model artifacts are written to disk."""
        data_dir = tmp_path / "data"
        output_dir = tmp_path / "model"
        store = CryptoDataStore(data_dir)

        bars = _generate_price_data(500)
        store.save("BTC", "1d", bars)

        trainer = CryptoModelTrainer(
            data_dir=str(data_dir), output_dir=str(output_dir),
        )
        trainer.train(
            assets=["BTC"], val_year=2024,
            strike_pcts=[0.95, 1.05], expiry_days=[7],
        )

        assert (output_dir / "model.json").exists()
        assert (output_dir / "features.json").exists()
        assert (output_dir / "metrics.json").exists()

    def test_no_data_raises(self, tmp_path):
        """Empty store should raise ValueError."""
        trainer = CryptoModelTrainer(
            data_dir=str(tmp_path / "empty"),
            output_dir=str(tmp_path / "model"),
        )
        with pytest.raises(ValueError, match="No training samples"):
            trainer.train(assets=["BTC"], val_year=2024)

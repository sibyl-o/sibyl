"""Crypto trainer integration tests.

Validates the full ML pipeline: data → sample generation → 4-way split
→ XGBoost training → feature pruning → calibration → model save → load → predict.

Tests go through the trainer/model public API (not storage internals) so they
remain valid regardless of whether crypto data lives in parquet or TimescaleDB.

Requires: data/crypto/ with BTC_1d.parquet and ETH_1d.parquet.

Mark: @pytest.mark.integration (opt-in, excluded by default).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.domains.crypto.trainer import CryptoModelTrainer

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


@pytest.mark.timeout(300)
class TestCryptoTrainerPipeline:
    """Test the full crypto training pipeline with real data."""

    def test_sample_generation(self, crypto_data_dir: Path, tmp_path: Path) -> None:
        """Generate training samples from real BTC data."""
        trainer = CryptoModelTrainer(
            data_dir=str(crypto_data_dir),
            output_dir=str(tmp_path / "model"),
        )
        samples = trainer._generate_samples(
            assets=["BTC"],
            strike_pcts=[0.95, 1.0, 1.05],
            expiry_days=[1, 7],
        )
        assert not samples.empty, "No samples generated from real data"
        assert "label" in samples.columns
        assert "as_of" in samples.columns
        assert len(samples) >= 100, f"Too few samples: {len(samples)}"

    def test_four_way_val_split_sizes(
        self,
        crypto_data_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Train and verify the 4-way validation split ratios (60/28/12)."""
        trainer = CryptoModelTrainer(
            data_dir=str(crypto_data_dir),
            output_dir=str(tmp_path / "model"),
        )
        metrics = trainer.train(
            assets=["BTC"],
            strike_pcts=[0.95, 1.0, 1.05],
            expiry_days=[1, 7],
        )
        assert "n_val_es" in metrics
        assert "n_val_cal_prune" in metrics
        assert "n_val_cal_calibrate" in metrics

        total_val = (
            metrics["n_val_es"] + metrics["n_val_cal_prune"] + metrics["n_val_cal_calibrate"]
        )
        assert abs(metrics["n_val_es"] / total_val - 0.60) < 0.05
        assert abs(metrics["n_val_cal_prune"] / total_val - 0.28) < 0.05
        assert abs(metrics["n_val_cal_calibrate"] / total_val - 0.12) < 0.05

    def test_train_save_load_predict(
        self,
        crypto_data_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Full pipeline: train → save → load → predict."""
        from sibyl.domains.base import ContractMetadata
        from sibyl.domains.crypto.data.store import CryptoDataStore
        from sibyl.domains.crypto.model import CryptoPredictionModel

        output_dir = tmp_path / "model"
        trainer = CryptoModelTrainer(
            data_dir=str(crypto_data_dir),
            output_dir=str(output_dir),
        )
        metrics = trainer.train(
            assets=["BTC"],
            strike_pcts=[0.95, 1.0, 1.05],
            expiry_days=[1, 7],
        )
        assert metrics["accuracy"] > 0.5, "Model should beat random"
        assert 0.0 < metrics["auc"] <= 1.0
        assert (output_dir / "model.json").exists()
        assert (output_dir / "features.json").exists()

        # Load and predict
        model = CryptoPredictionModel(model_dir=str(output_dir))
        model.load()

        metadata = ContractMetadata(
            domain="crypto",
            contract_type="price_threshold",
            raw_id="KXBTC-270615-T100000",
            extra={"asset": "BTC", "strike": 100_000, "direction": "above"},
        )

        store = CryptoDataStore(str(crypto_data_dir))
        prices = store.load("BTC", "1d")

        result = model.predict_full(
            "KXBTC-270615-T100000",
            metadata,
            prices=prices,
        )
        assert "probability" in result
        assert 0.0 < result["probability"] < 1.0

    def test_feature_pruning_reduces_features(
        self,
        crypto_data_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Feature pruning should reduce feature count below full extractor output."""
        trainer = CryptoModelTrainer(
            data_dir=str(crypto_data_dir),
            output_dir=str(tmp_path / "model"),
        )
        trainer.train(
            assets=["BTC"],
            strike_pcts=[0.95, 1.0, 1.05],
            expiry_days=[1, 7],
            min_feature_importance=0.005,
        )
        features_path = tmp_path / "model" / "features.json"
        assert features_path.exists()
        features = json.loads(features_path.read_text())
        # Full extractor has 80 features; pruned should be fewer
        assert len(features) < 80, f"Expected pruning to reduce features, got {len(features)}"

    @pytest.mark.timeout(300)
    def test_multi_asset_training(
        self,
        crypto_data_dir: Path,
        tmp_path: Path,
    ) -> None:
        """Train on both BTC and ETH — more samples, same pipeline."""
        trainer = CryptoModelTrainer(
            data_dir=str(crypto_data_dir),
            output_dir=str(tmp_path / "model"),
        )
        metrics = trainer.train(
            assets=["BTC", "ETH"],
            strike_pcts=[0.95, 1.05],
            expiry_days=[1, 7],
        )
        assert metrics["accuracy"] > 0.5
        assert metrics["n_train"] > 0
        assert metrics["n_val"] > 0
